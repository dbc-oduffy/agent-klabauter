"""shape_codex_child gives a sandboxed parent's codex child a writable per-run CODEX_HOME."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.codex_runner import codex_spawn_env as cse


@pytest.fixture(autouse=True)
def _no_pwsh_check(monkeypatch):
    monkeypatch.setattr(cse, "check_pwsh_launchable", lambda env: None)


@pytest.fixture(autouse=True)
def _not_a_doe_box(monkeypatch):
    monkeypatch.setattr(cse, "live_plugin_root", lambda: "")


@pytest.fixture(autouse=True)
def _installed_plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(_plugin(tmp_path / "installed")))


@pytest.fixture(autouse=True)
def _synthetic_pin(tmp_path_factory, monkeypatch):
    root = _plugin(tmp_path_factory.mktemp("pin-src"))
    manifest = root / ".coordinator" / "expected-manifest.json"
    required = ["pickup", "sizing", "handoff", "workstream-complete"]
    paths = json.loads(manifest.read_text(encoding="utf-8"))["paths"]
    pin = {
        "coordinator": "182bd4cceeae",
        "manifest_blob": _blob(manifest.read_bytes()),
        "required": required,
        "files": {k: v for k, v in paths.items() if k.split("/")[1] in required},
    }
    monkeypatch.setattr(cse, "_load_pin", lambda: pin)


def _real_home(tmp_path: Path) -> Path:
    real = tmp_path / "real-codex"
    (real / "sessions").mkdir(parents=True)
    (real / "auth.json").write_text('{"k": 1}', encoding="utf-8")
    (real / "config.toml").write_text("m = 1", encoding="utf-8")
    (real / "sessions" / "s.jsonl").write_text("x", encoding="utf-8")
    return real


@pytest.mark.parametrize("flag", ["CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"])
def test_sandboxed_parent_gets_run_home_seeded_with_auth(tmp_path, flag):
    real = _real_home(tmp_path)
    run = tmp_path / "run"
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=run, environ={flag: "1", "CODEX_HOME": str(real)})
    home = Path(env["CODEX_HOME"])
    assert home.is_relative_to(run)
    assert (home / "auth.json").read_text(encoding="utf-8") == '{"k": 1}'
    assert (home / "config.toml").is_file()
    assert not (home / "sessions").exists()


def test_writable_real_home_without_writable_root_is_left_alone(tmp_path):
    real = _real_home(tmp_path)
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=None, environ={"CODEX_HOME": str(real)})
    assert "CODEX_HOME" not in env


def test_worker_launch_on_writable_real_home_gets_home_without_em_agents_md(tmp_path):
    real = _real_home(tmp_path)
    (real / "hooks.json").write_text("{}", encoding="utf-8")
    (real / "AGENTS.md").write_text(
        "run `coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json`\n",
        encoding="utf-8",
    )
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(real)})
    home = Path(env["CODEX_HOME"])
    assert home.is_relative_to(tmp_path / "run")
    assert (home / "auth.json").is_file() and (home / "config.toml").is_file() and (home / "hooks.json").is_file()
    assert not (home / "AGENTS.md").exists()
    effective = "".join(p.read_text(encoding="utf-8") for p in home.iterdir() if p.is_file())
    assert "engine_ask.submit" not in effective and "em-submit.json" not in effective


def test_worker_home_drops_a_stale_agents_md(tmp_path):
    real = _real_home(tmp_path)
    stale = tmp_path / "run" / "scratch" / "codex-home"
    stale.mkdir(parents=True)
    (stale / "AGENTS.md").write_text("engine_ask.submit", encoding="utf-8")
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(real)})
    assert not (Path(env["CODEX_HOME"]) / "AGENTS.md").exists()


def test_unwritable_real_home_gets_run_home(tmp_path, monkeypatch):
    real = _real_home(tmp_path)
    monkeypatch.setattr(cse, "_home_writable", lambda home: False)
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(real)})
    assert (Path(env["CODEX_HOME"]) / "auth.json").is_file()


def test_worker_home_keeps_the_model_catalogue_for_effort_validation(tmp_path):
    real = _real_home(tmp_path)
    (real / "models_cache.json").write_text('{"models": []}', encoding="utf-8")
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(real)})
    assert (Path(env["CODEX_HOME"]) / "models_cache.json").read_text(encoding="utf-8") == '{"models": []}'


def _blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


_TREES = {
    "pickup/SKILL.md": "pickup\n",
    "sizing/SKILL.md": "sizing\n",
    "handoff/SKILL.md": "handoff ${CLAUDE_PLUGIN_ROOT}\n",
    "handoff/residue/010-write.md": "write\n",
    "workstream-complete/SKILL.md": "wc\n",
    "other/SKILL.md": "other\n",
}


def _plugin(tmp_path: Path, listed=("pickup", "sizing", "handoff", "workstream-complete"), handoff=None) -> Path:
    root = tmp_path / "plugin"
    files = {f"skills/{k}": v for k, v in _TREES.items()}
    if handoff is not None:
        files["skills/handoff/SKILL.md"] = handoff
    files["skills/codex-core-skills.txt"] = "# core\n" + "".join(f"{n}\n" for n in listed)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="")
    manifest = {"schema": 1, "paths": {rel: _blob(text.encode()) for rel, text in files.items()}}
    (root / ".coordinator").mkdir()
    (root / ".coordinator" / "expected-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def _worker(tmp_path: Path, plugin: Path | None, environ_extra=None):
    real = tmp_path / "real-codex"
    if not real.exists():
        _real_home(tmp_path)
    env: dict[str, str] = {}
    environ = {"CODEX_HOME": str(real), **(environ_extra or {})}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ=environ, plugin_root=plugin)
    return Path(env["CODEX_HOME"])


def _no_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: "")
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: "")
    monkeypatch.setattr(
        cse, "resolve_content_root_spawn_free", lambda *, environ=None: (environ or {}).get("MACHINE_LOCAL_REPOS_CONTENT_ROOT")
    )


def _record(home: Path) -> dict:
    records = sorted(home.glob("skills-projection.*.json"), key=lambda p: p.stat().st_mtime)
    assert records, list(home.iterdir())
    return json.loads(records[-1].read_text(encoding="utf-8"))


def _unavailable(home: Path, reason: str) -> dict:
    record = _record(home)
    assert record["status"] == "unavailable"
    assert record["reason"] == reason
    return record


def _gen(home: Path) -> Path:
    """The generation directory a worker's pinned skills were materialised in (under the base home)."""
    base = home.parent.parent if home.parent.name == "launches" else home
    gens = [d for d in (base / "skill-generations" / ".gen").iterdir() if ".tmp-" not in d.name]
    assert len(gens) == 1, gens
    return gens[0]


def _hashes(skills: Path, name: str) -> dict[str, str]:
    return {p.relative_to(skills).as_posix(): _blob(p.read_bytes()) for p in sorted((skills / name).rglob("*")) if p.is_file()}


def test_worker_home_holds_the_pinned_core_trees_with_pin_equal_hashes(tmp_path):
    plugin = _plugin(tmp_path)
    pins = json.loads((plugin / ".coordinator" / "expected-manifest.json").read_text(encoding="utf-8"))["paths"]
    skills = _gen(_worker(tmp_path, plugin))
    for name in ("pickup", "sizing", "handoff", "workstream-complete"):
        got = _hashes(skills, name)
        assert got
        assert all(pins[f"skills/{rel}"] == digest for rel, digest in got.items())
    assert (skills / "handoff" / "residue" / "010-write.md").is_file()


def test_worker_home_does_not_project_a_skill_outside_the_list(tmp_path):
    skills = _worker(tmp_path, _plugin(tmp_path)) / "skills"
    assert not (skills / "other").exists()


def test_plugin_root_resolves_from_child_env_when_not_passed(tmp_path):
    plugin = _plugin(tmp_path)
    env = {"CLAUDE_PLUGIN_ROOT": str(plugin)}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(_real_home(tmp_path))})
    assert (_gen(Path(env["CODEX_HOME"])) / "handoff" / "SKILL.md").is_file()
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "projected"


def _launch(tmp_path: Path, env: dict, environ_extra=None, plugin=None):
    real = tmp_path / "real-codex"
    if not real.exists():
        _real_home(tmp_path)
    environ = {"CODEX_HOME": str(real), **(environ_extra or {})}
    _, projection = cse.shape_codex_child_launch(env, writable_root=tmp_path / "run", environ=environ, plugin_root=plugin)
    return projection


def _stale_plugin(tmp_path: Path) -> Path:
    root = _plugin(tmp_path / "stale-src", listed=("pickup", "sizing"))
    for gone in ("handoff", "workstream-complete"):
        shutil.rmtree(root / "skills" / gone)
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in (root / "skills").rglob("*") if p.is_file()}
    manifest = {"schema": 1, "paths": {rel: _blob(data) for rel, data in files.items()}, "stale": True}
    (root / ".coordinator" / "expected-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def test_pin_file_binds_the_published_content_for_the_four_required_skills():
    pin = json.loads(cse.PIN_PATH.read_text(encoding="utf-8"))
    assert (pin["coordinator"], pin["manifest_blob"]) == (
        "182bd4cceeae656b8abe1f58a0e3e110d8129d66",
        "d407f57ff948836ea1640b24b78b706b9b8e2243",
    )
    assert pin["required"] == ["pickup", "sizing", "handoff", "workstream-complete"]
    assert {k.split("/")[1] for k in pin["files"]} == set(pin["required"])
    assert all(k.startswith("skills/") and len(v) == 40 for k, v in pin["files"].items())


def test_pinned_content_projects_all_four(tmp_path):
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env, plugin=_plugin(tmp_path))
    assert projection.status == "projected" and projection.pin == "182bd4cceeae"
    assert sorted(projection.skills) == ["handoff", "pickup", "sizing", "workstream-complete"]
    assert projection.launch_id and projection.generation


def test_coherent_stale_cache_is_stale_naming_missing(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    stale = _stale_plugin(tmp_path)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(stale))
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env)
    assert projection.status == "stale" and sorted(projection.missing) == ["handoff", "workstream-complete"]
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "skills-projection-stale:required-skills-missing"
    assert not (Path(env["CODEX_HOME"]) / "skills" / "pickup").exists()
    assert _record(Path(env["CODEX_HOME"]))["status"] == "stale"


def test_stale_cache_only_is_stale_naming_handoff_and_workstream_complete(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(_stale_plugin(tmp_path)))
    projection = _launch(tmp_path, {})
    assert (projection.status, sorted(projection.missing)) == ("stale", ["handoff", "workstream-complete"])


def test_stale_cache_and_active_content_both_present_selects_content_all_four(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(_stale_plugin(tmp_path)))
    shutil.copytree(_plugin(tmp_path / "src"), tmp_path / "doe" / "coordinator")
    projection = _launch(tmp_path, {"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(tmp_path / "doe")})
    assert projection.status == "projected" and projection.rung == "content_root"
    assert sorted(projection.skills) == ["handoff", "pickup", "sizing", "workstream-complete"]


def test_stale_cache_of_another_manifest_naming_every_skill_is_still_stale(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    other = _plugin(tmp_path / "other")
    (other / ".coordinator" / "expected-manifest.json").write_text(json.dumps({"paths": {}, "other": 1}), encoding="utf-8")
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(other))
    projection = _launch(tmp_path, {})
    assert (projection.status, projection.reason, projection.missing) == ("stale", "manifest-mismatch", ())


def test_manifest_identity_requires_full_object_id(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    plugin = _plugin(tmp_path / "prefix-only")
    full = _blob((plugin / ".coordinator" / "expected-manifest.json").read_bytes())
    pin = dict(cse._load_pin(), manifest_blob=full[:12])
    monkeypatch.setattr(cse, "_load_pin", lambda: pin)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(plugin))
    projection = _launch(tmp_path, {})
    assert (projection.status, projection.reason) == ("stale", "manifest-mismatch")
    pin["manifest_blob"] = full
    assert _launch(tmp_path / "again", {}).status == "projected"


def test_git_checkout_with_no_manifest_validates_by_tracked_blobs(tmp_path, monkeypatch):
    import subprocess

    _no_root(tmp_path, monkeypatch)
    doe = tmp_path / "doe" / "coordinator"
    shutil.copytree(_plugin(tmp_path / "src"), doe)
    (doe / ".coordinator" / "expected-manifest.json").unlink()
    (doe / ".coordinator").rmdir()
    git = ["git", "-C", str(doe.parent), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)
    files = {
        f"skills/{rel}": _blob((doe / "skills" / rel).read_bytes())
        for rel in ("pickup/SKILL.md", "sizing/SKILL.md", "handoff/SKILL.md", "handoff/residue/010-write.md", "workstream-complete/SKILL.md")
    }
    monkeypatch.setattr(cse, "_load_pin", lambda: {"coordinator": "c", "manifest_blob": "m", "required": ["pickup", "sizing", "handoff", "workstream-complete"], "files": files})
    child = {"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(doe.parent)}
    assert _launch(tmp_path, dict(child)).status == "projected"
    files["skills/handoff/SKILL.md"] = "0" * 40
    assert _launch(tmp_path / "again", dict(child)).status == "stale"


def test_child_env_root_wins_over_parent_environ(tmp_path):
    intended, wrong = _plugin(tmp_path / "intended"), _stale_plugin(tmp_path)
    env = {"CLAUDE_PLUGIN_ROOT": str(intended)}
    projection = _launch(tmp_path, env, {"CLAUDE_PLUGIN_ROOT": str(wrong)})
    assert projection.status == "projected" and projection.root == str(intended)
    assert env["CLAUDE_PLUGIN_ROOT"] == str(intended)


def test_explicit_root_differing_from_child_env_is_root_split(tmp_path, capsys):
    a, b = _plugin(tmp_path / "a"), _plugin(tmp_path / "b")
    env = {"CLAUDE_PLUGIN_ROOT": str(a)}
    projection = _launch(tmp_path, env, plugin=b)
    assert projection.status == "root-split" and str(a) in projection.detail and str(b) in projection.detail
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "skills-projection-root-split:root-split"
    assert "CLAUDE_PLUGIN_ROOT" not in env
    assert not (Path(env["CODEX_HOME"]) / "skills").exists()
    assert "skills-projection-root-split" in capsys.readouterr().err


def test_explicit_validated_root_is_honoured(tmp_path):
    plugin = _plugin(tmp_path / "x")
    env = {"CLAUDE_PLUGIN_ROOT": str(plugin)}
    projection = _launch(tmp_path, env, plugin=plugin)
    assert projection.status == "projected" and projection.root == str(plugin)
    projection = _launch(tmp_path, {}, plugin=plugin)
    assert projection.status == "projected" and projection.rung == "plugin_root"


def test_explicit_root_failing_pin_is_stale(tmp_path):
    stale = _stale_plugin(tmp_path)
    projection = _launch(tmp_path, {}, plugin=stale)
    assert projection.status == "stale" and sorted(projection.missing) == ["handoff", "workstream-complete"]
    assert projection.root == str(stale)


@pytest.mark.parametrize("victim", ["handoff/SKILL.md", "handoff/residue/010-write.md", "workstream-complete/SKILL.md"])
def test_mismatched_source_hash_launches_with_typed_degradation(tmp_path, victim, capsys):
    plugin = _plugin(tmp_path)
    (plugin / "skills" / victim).write_text("tampered\n", encoding="utf-8")
    record = _unavailable(_worker(tmp_path, plugin), "hash-mismatch")
    assert victim in record["detail"]
    assert "(hash-mismatch)" in capsys.readouterr().err


def test_missing_source_skill_degrades_with_source_missing(tmp_path):
    plugin = _plugin(tmp_path)
    shutil.rmtree(plugin / "skills" / "workstream-complete")
    _unavailable(_worker(tmp_path, plugin), "source-missing")


def test_pinned_file_gone_from_a_tree_degrades_with_source_missing(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "skills" / "handoff" / "residue" / "010-write.md").unlink()
    _unavailable(_worker(tmp_path, plugin), "source-missing")


def test_unpinned_extra_file_degrades_with_unpinned(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "skills" / "handoff" / "extra.md").write_text("x", encoding="utf-8")
    _unavailable(_worker(tmp_path, plugin), "unpinned")


def test_missing_manifest_list_or_plugin_root_degrades_with_typed_reasons(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    (plugin / "skills" / "codex-core-skills.txt").unlink()
    _unavailable(_worker(tmp_path, plugin), "list-missing")
    (plugin / ".coordinator" / "expected-manifest.json").unlink()
    _unavailable(_worker(tmp_path, plugin), "unverifiable")
    _no_root(tmp_path, monkeypatch)
    _unavailable(_worker(tmp_path, None), "plugin-root-missing")


def test_no_root_launches_with_typed_degradation(tmp_path, monkeypatch, capsys):
    _no_root(tmp_path, monkeypatch)
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(_real_home(tmp_path))})
    home = Path(env["CODEX_HOME"])
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "skills-projection-unavailable:plugin-root-missing"
    record = _record(home)
    assert record["status"] == "unavailable" and record["reason"] == "plugin-root-missing"
    err = [line for line in capsys.readouterr().err.splitlines() if "skills-projection-unavailable" in line]
    assert len(err) == 1 and "plugin-root-missing" in err[0]


def test_mismatched_pin_launches_with_typed_degradation(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    doe = _plugin(tmp_path / "doe-src")
    shutil.copytree(doe, tmp_path / "doe" / "coordinator")
    (tmp_path / "doe" / "coordinator" / "skills" / "pickup" / "SKILL.md").write_text("tampered\n", encoding="utf-8")
    env: dict[str, str] = {"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(tmp_path / "doe")}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(_real_home(tmp_path))})
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "skills-projection-unavailable:hash-mismatch"
    assert Path(env["CODEX_HOME"]).is_relative_to(tmp_path / "run")


def test_only_repos_content_root_resolves_and_projects_pinned_trees(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    shutil.copytree(_plugin(tmp_path / "doe-src"), tmp_path / "doe" / "coordinator")
    env: dict[str, str] = {"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(tmp_path / "doe")}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(_real_home(tmp_path))})
    home = Path(env["CODEX_HOME"])
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "projected"
    record = _record(home)
    assert record["status"] == "projected" and record["rung"] == "content_root"
    assert sorted(record["skills"]) == ["handoff", "pickup", "sizing", "workstream-complete"]
    pins = json.loads((tmp_path / "doe" / "coordinator" / ".coordinator" / "expected-manifest.json").read_text(encoding="utf-8"))["paths"]
    for name in record["skills"]:
        got = _hashes(_gen(home), name)
        assert got and all(pins[f"skills/{rel}"] == digest for rel, digest in got.items())


def test_content_root_rung_prefers_the_nested_coordinator_dir_and_needs_the_core_list(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    shutil.copytree(_plugin(tmp_path / "src"), tmp_path / "repo" / "coordinator")
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda **kw: str(tmp_path / "repo"))
    assert cse._resolve_plugin_root({}) == (str(tmp_path / "repo" / "coordinator"), "content_root")
    (tmp_path / "repo" / "coordinator" / "skills" / "codex-core-skills.txt").unlink()
    assert cse._resolve_plugin_root({}) == ("", "")


def test_existing_rungs_keep_their_order_ahead_of_the_new_ones(tmp_path, monkeypatch):
    shutil.copytree(_plugin(tmp_path / "src"), tmp_path / "doe" / "coordinator")
    child = {"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(tmp_path / "doe")}
    assert cse._resolve_plugin_root({**child, "CLAUDE_PLUGIN_ROOT": "/env"}) == ("/env", "CLAUDE_PLUGIN_ROOT")
    assert cse._resolve_plugin_root(child)[1] == "installed_cache"


def test_refused_projection_still_points_child_env_at_the_worker_home(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "skills" / "pickup" / "SKILL.md").write_text("tampered\n", encoding="utf-8")
    env: dict[str, str] = {}
    cse.shape_codex_child(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(_real_home(tmp_path))}, plugin_root=plugin)
    assert Path(env["CODEX_HOME"]).is_relative_to(tmp_path / "run")
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "skills-projection-unavailable:hash-mismatch"


def test_non_worker_isolation_projects_no_skills(tmp_path):
    real = _real_home(tmp_path)
    env: dict[str, str] = {}
    cse._isolate_codex_home(env, tmp_path / "run", {"CODEX_SANDBOX": "1", "CODEX_HOME": str(real)})
    assert not (Path(env["CODEX_HOME"]) / "skills").exists()


def test_overlapping_worker_starts_on_one_checkout_home_both_see_full_pinned_trees(tmp_path):
    import threading

    plugin = _plugin(tmp_path)
    _real_home(tmp_path)
    pins = json.loads((plugin / ".coordinator" / "expected-manifest.json").read_text(encoding="utf-8"))["paths"]
    barrier = threading.Barrier(4)
    seen: list[Path] = []
    errors: list[BaseException] = []

    def start() -> None:
        try:
            barrier.wait()
            home = _worker(tmp_path, plugin)
            skills = _gen(home)
            for name in ("pickup", "sizing", "handoff", "workstream-complete"):
                got = _hashes(skills, name)
                assert got and all(pins[f"skills/{rel}"] == digest for rel, digest in got.items())
            assert (skills / "handoff" / "residue" / "010-write.md").is_file()
            seen.append(home)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert len(set(seen)) == 1 and len(seen) == 4


def test_seeded_home_is_not_refused_while_the_refresh_lock_is_held(tmp_path):
    plugin = _plugin(tmp_path)
    home = _worker(tmp_path, plugin)
    seed = cse._seeder()
    with seed._skill_refresh_lock((home / "skill-generations").resolve()):
        assert seed.seed_pinned_core_skills(home / "skill-generations", plugin / "skills", wait_seconds=0) == [
            "pickup", "sizing", "handoff", "workstream-complete"
        ]


_FOUR = ("pickup", "sizing", "handoff", "workstream-complete")


def _tree(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


def _pin_of(plugin: Path) -> dict:
    manifest = plugin / ".coordinator" / "expected-manifest.json"
    paths = json.loads(manifest.read_text(encoding="utf-8"))["paths"]
    return {
        "coordinator": "182bd4cceeae",
        "manifest_blob": _blob(manifest.read_bytes()),
        "required": list(_FOUR),
        "files": {k: v for k, v in paths.items() if k.split("/")[1] in _FOUR},
    }


def _no_links(root: Path) -> None:
    assert not root.is_symlink()
    for p in root.rglob("*"):
        assert not p.is_symlink(), p


def test_per_launch_home_holds_real_copy_of_generation(tmp_path):
    plugin = _plugin(tmp_path)
    home = _worker(tmp_path, plugin)
    gen = _gen(home)
    for name in _FOUR:
        skill = home / "skills" / name
        assert skill.is_dir() and not skill.is_symlink()
        _no_links(skill)
        assert _tree(skill) == _tree(gen / name) == _tree(plugin / "skills" / name)


def test_child_env_public_root_wins_over_ambient_two_skill_tree(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", __import__("coordinator_core.resolve_coordinator_clone", fromlist=["x"]).resolve_content_root_spawn_free)
    ambient = _stale_plugin(tmp_path)
    public = _plugin(tmp_path / "public")
    monkeypatch.setenv("COORDINATOR_ROOT", str(ambient))
    env = {"COORDINATOR_ROOT": str(public)}
    projection = _launch(tmp_path, env, {"COORDINATOR_ROOT": str(ambient)})
    assert projection.status == "projected" and projection.root == str(public)
    assert sorted(projection.skills) == sorted(_FOUR)
    assert all((Path(env["CODEX_HOME"]) / "skills" / name / "SKILL.md").is_file() for name in _FOUR)


def test_ambient_registry_override_is_not_read_for_the_content_root_rung(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    shutil.copytree(_plugin(tmp_path / "src"), tmp_path / "doe" / "coordinator")
    monkeypatch.setenv("MACHINE_LOCAL_REPOS_CONTENT_ROOT", str(tmp_path / "doe"))
    assert cse._resolve_plugin_root({}) == ("", "")
    assert cse._resolve_plugin_root({"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(tmp_path / "doe")})[1] == "content_root"


def test_source_mutation_after_seed_leaves_worker_bytes_unchanged(tmp_path):
    plugin = _plugin(tmp_path)
    home = _worker(tmp_path, plugin)
    before = {name: _tree(home / "skills" / name) for name in _FOUR}
    (plugin / "skills" / "handoff" / "SKILL.md").write_text("changed\n", encoding="utf-8")
    (plugin / "skills" / "workstream-complete" / "SKILL.md").write_text("changed\n", encoding="utf-8")
    assert {name: _tree(home / "skills" / name) for name in _FOUR} == before
    assert _hashes(home / "skills", "handoff") == {k: v for k, v in _hashes(_gen(home), "handoff").items()}


def test_two_generations_in_one_scratch_each_worker_reads_its_own_bytes(tmp_path, monkeypatch):
    a, b = _plugin(tmp_path / "a", handoff="handoff A\n"), _plugin(tmp_path / "b", handoff="handoff B\n")
    pin = {}
    monkeypatch.setattr(cse, "_load_pin", lambda: pin)
    pin.update(_pin_of(a))
    env_a: dict[str, str] = {}
    first = _launch(tmp_path, env_a, plugin=a)
    pin.clear()
    pin.update(_pin_of(b))
    env_b: dict[str, str] = {}
    second = _launch(tmp_path, env_b, plugin=b)
    home_a, home_b = Path(env_a["CODEX_HOME"]), Path(env_b["CODEX_HOME"])
    assert first.status == second.status == "projected" and home_a != home_b
    assert (home_a / "skills" / "handoff" / "SKILL.md").read_text(encoding="utf-8") == "handoff A\n"
    assert (home_b / "skills" / "handoff" / "SKILL.md").read_text(encoding="utf-8") == "handoff B\n"
    assert _tree(home_b / "skills" / "pickup") == _tree(home_a / "skills" / "pickup")
    assert _record(home_a)["launch_id"] == first.launch_id and _record(home_b)["launch_id"] == second.launch_id
    assert first.launch_id != second.launch_id


def test_degraded_second_launch_leaves_the_first_worker_view_and_receipt(tmp_path):
    plugin = _plugin(tmp_path)
    env_1: dict[str, str] = {}
    first = _launch(tmp_path, env_1, plugin=plugin)
    home_1 = Path(env_1["CODEX_HOME"])
    before = {name: _tree(home_1 / "skills" / name) for name in _FOUR}
    receipt_1 = _record(home_1)
    (plugin / "skills" / "handoff" / "SKILL.md").write_text("changed\n", encoding="utf-8")
    env_2: dict[str, str] = {}
    second = _launch(tmp_path, env_2, plugin=plugin)
    home_2 = Path(env_2["CODEX_HOME"])
    assert second.status == "unavailable" and second.reason == "hash-mismatch"
    assert home_2 != home_1 and not (home_2 / "skills").exists()
    assert {name: _tree(home_1 / "skills" / name) for name in _FOUR} == before
    assert env_1["COORDINATOR_SKILLS_PROJECTION"] == "projected"
    assert _record(home_1) == receipt_1 and receipt_1["launch_id"] == first.launch_id
    assert _record(home_2)["launch_id"] == second.launch_id != first.launch_id


def test_failure_after_the_first_exposed_skill_leaves_no_mixed_view(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    real_copytree, calls = shutil.copytree, []

    def flaky(src, dst, *args, **kwargs):
        calls.append(str(dst))
        if len(calls) == 2:
            raise PermissionError("injected")
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(cse.shutil, "copytree", flaky)
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env, plugin=plugin)
    base = tmp_path / "run" / "scratch" / "codex-home"
    assert not [e for e in (base / "skills").iterdir() if not e.name.startswith(".")] if (base / "skills").exists() else True
    assert not list((base / "skills").glob(".stage-*")) if (base / "skills").exists() else True
    home = Path(env["CODEX_HOME"])
    assert projection.status == "projected" and home != base
    assert all(_tree(home / "skills" / name) == _tree(plugin / "skills" / name) for name in _FOUR)


def test_unwritable_exposure_degrades_to_a_clean_home_and_still_launches(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    monkeypatch.setattr(cse.shutil, "copytree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("injected")))
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env, plugin=plugin)
    assert projection.status == "unavailable" and projection.reason == "projection-failed"
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "skills-projection-unavailable:projection-failed"
    assert not [e for e in (Path(env["CODEX_HOME"]) / "skills").iterdir()] if (Path(env["CODEX_HOME"]) / "skills").exists() else True


def _list_only_plugin(tmp_path: Path) -> Path:
    root = _plugin(tmp_path / "list-only")
    shutil.rmtree(root / ".coordinator")
    return root


def _scan(home: Path) -> set[str]:
    """What the upstream Codex loader finds: non-hidden `skills/<name>/SKILL.md` entries."""
    skills = home / "skills"
    return {e.name for e in skills.iterdir() if not e.name.startswith(".") and (e / "SKILL.md").is_file()} if skills.is_dir() else set()


def test_verified_first_candidate_survives_later_lookup_oserror(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)

    def boom(**kw):
        raise OSError("later lookup")

    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", boom)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(_plugin(tmp_path / "cache")))
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env)
    assert projection.status == "projected" and projection.rung == "installed_cache"
    assert sorted(projection.skills) == sorted(("pickup", "sizing", "handoff", "workstream-complete"))
    assert _scan(Path(env["CODEX_HOME"])) == {"pickup", "sizing", "handoff", "workstream-complete"}


def test_list_only_candidate_is_unverifiable_later_verified_projects(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    listed = _list_only_plugin(tmp_path)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(listed))
    shutil.copytree(_plugin(tmp_path / "src"), tmp_path / "doe" / "coordinator")
    projection = _launch(tmp_path, {"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(tmp_path / "doe")})
    assert projection.status == "projected" and projection.rung == "content_root"
    assert f"installed_cache|{listed}|unverifiable" in projection.candidates
    assert projection.candidates[-1].endswith("|verified")


def test_list_only_candidate_alone_degrades_non_refusing_with_unverifiable_trail(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    listed = _list_only_plugin(tmp_path)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(listed))
    projection = _launch(tmp_path, {})
    assert projection.status == "unavailable" and projection.reason == "unverifiable"
    assert projection.candidates == (f"installed_cache|{listed}|unverifiable",)


def test_explicitly_bound_list_only_root_does_not_fall_through_to_the_ladder(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    shutil.copytree(_plugin(tmp_path / "src"), tmp_path / "doe" / "coordinator")
    projection = _launch(tmp_path, {}, {"MACHINE_LOCAL_REPOS_CONTENT_ROOT": str(tmp_path / "doe")}, plugin=_list_only_plugin(tmp_path))
    assert projection.status == "unavailable" and projection.reason == "unverifiable" and projection.rung == "plugin_root"


def test_fresh_home_oserror_no_skills_nonempty_launch_id(tmp_path, monkeypatch):
    monkeypatch.setattr(cse, "_select_root", lambda *a, **k: (_ for _ in ()).throw(OSError("selector")))
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env)
    assert projection.status == "unavailable" and projection.launch_id and projection.pin == "182bd4cceeae"
    assert _scan(Path(env["CODEX_HOME"])) == set()
    assert _record(Path(env["CODEX_HOME"]))["launch_id"] == projection.launch_id


def test_reused_home_prior_handoff_hidden_on_degradation(tmp_path, monkeypatch):
    first_env: dict[str, str] = {}
    assert _launch(tmp_path, first_env, plugin=_plugin(tmp_path)).status == "projected"
    first_home = Path(first_env["CODEX_HOME"])
    assert (first_home / "skills" / "handoff" / "SKILL.md").is_file()
    monkeypatch.setattr(cse, "_select_root", lambda *a, **k: (_ for _ in ()).throw(OSError("selector")))
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env)
    assert projection.status == "unavailable" and projection.launch_id
    assert _scan(Path(env["CODEX_HOME"])) == set()
    assert (first_home / "skills" / "handoff" / "SKILL.md").is_file()


def test_upstream_scan_sees_exactly_four_from_this_generation(tmp_path):
    plugin = _plugin(tmp_path)
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env, plugin=plugin)
    home = Path(env["CODEX_HOME"])
    assert projection.status == "projected"
    found = {}
    for entry in sorted((home / "skills").iterdir()):
        if entry.name.startswith("."):
            continue
        assert (entry / "SKILL.md").is_file()
        found[entry.name] = _tree(entry)
    assert sorted(found) == sorted(_FOUR)
    assert all(found[n] == _tree(plugin / "skills" / n) for n in _FOUR)
    assert not any(p.name == "SKILL.md" for e in (home / "skills").iterdir() if not e.name.startswith(".") for p in e.rglob("*") if p.parent != e)


def test_plugin_root_exported_only_when_verified_and_workstream_complete_refs_resolve(tmp_path):
    plugin = _plugin(tmp_path)
    refs = ("snippets/workstream-complete-close.md", "docs/computed/workstream.md", "bin/assembly_facade.py")
    for rel in refs:
        (plugin / rel).parent.mkdir(parents=True, exist_ok=True)
        (plugin / rel).write_text("x\n", encoding="utf-8")
    env = {"CLAUDE_PLUGIN_ROOT": str(plugin)}
    assert _launch(tmp_path, env).status == "projected"
    assert all((Path(env["CLAUDE_PLUGIN_ROOT"]) / rel).is_file() for rel in refs)
    degraded_env = {"CLAUDE_PLUGIN_ROOT": str(plugin)}
    (plugin / "skills" / "handoff" / "SKILL.md").write_text("tampered\n", encoding="utf-8")
    assert _launch(tmp_path, degraded_env).status == "unavailable" and "CLAUDE_PLUGIN_ROOT" not in degraded_env


def test_plugin_root_is_exported_only_when_verified(tmp_path):
    plugin = _plugin(tmp_path)
    env = {"CLAUDE_PLUGIN_ROOT": str(plugin)}
    assert _launch(tmp_path, env).status == "projected" and env["CLAUDE_PLUGIN_ROOT"] == str(plugin)
    (plugin / "skills" / "handoff" / "SKILL.md").write_text("tampered\n", encoding="utf-8")
    degraded = {"CLAUDE_PLUGIN_ROOT": str(plugin)}
    projection = _launch(tmp_path, degraded)
    assert projection.status == "unavailable" and "CLAUDE_PLUGIN_ROOT" not in degraded
    assert degraded["COORDINATOR_SKILLS_PROJECTION"] == "skills-projection-unavailable:hash-mismatch"


def test_receipt_records_root_pin_and_manifest_hash_of_the_validated_root(tmp_path):
    projection = _launch(tmp_path, {}, plugin=_plugin(tmp_path))
    receipt = cse.projection_receipt(projection)
    assert (receipt["pin"], receipt["root"]) == ("182bd4cceeae", projection.root)
    assert receipt["manifest_hash"] == cse._load_pin()["manifest_blob"] and receipt["launch_id"]


def test_user_skills_fallback_never_masks_miss(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    user = tmp_path / "user-home"
    (user / ".agents" / "skills" / "handoff").mkdir(parents=True)
    (user / ".agents" / "skills" / "handoff" / "SKILL.md").write_text("user handoff\n", encoding="utf-8")
    env = {"HOME": str(user)}
    projection = _launch(tmp_path, env)
    assert projection.status == "unavailable"
    assert not (Path(env["CODEX_HOME"]) / "skills" / "handoff").exists()
    masked = cse.projection_receipt(projection)["masked_by_user_skills"]
    assert masked == {"pickup": False, "sizing": False, "handoff": True, "workstream-complete": False}
    assert _record(Path(env["CODEX_HOME"]))["masked_by_user_skills"]["handoff"] is True


def test_ambient_installed_plugin_env_is_not_a_child_env_rung(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: str(_plugin(tmp_path / "ambient")))
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(_plugin(tmp_path / "ambient-env")))
    assert cse._resolve_plugin_root({}) == ("", "")
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT")
    assert cse._resolve_plugin_root({})[1] == "installed_plugin"


def _doe_box(tmp_path: Path, monkeypatch, *, breadcrumb: bool) -> Path:
    """A DoE box under tmp_path: a clone whose coordinator/ lists all four core skills, a stale 0.1.0 cache."""
    clone = tmp_path / "doe-clone"
    shutil.copytree(_plugin(tmp_path / "doe-src"), clone / "coordinator")
    (clone / "coordinator" / "canonical-structure.yaml").write_text("x: 1\n", encoding="utf-8")
    claude = tmp_path / "claude"
    claude.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    inst = cse._installer()
    monkeypatch.setattr(inst, "_registry_flat", lambda: {})
    if breadcrumb:
        (claude / ".coordinator-plugin-root").write_text(str(clone / "coordinator"), encoding="utf-8")
        monkeypatch.setattr(inst, "doe_evidence_values", lambda: [])
    else:
        monkeypatch.setattr(inst, "doe_evidence_values", lambda: [str(clone)])
    monkeypatch.setattr(cse, "live_plugin_root", _real_live_root)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(_stale_plugin(tmp_path)))
    return clone / "coordinator"


_real_live_root = cse.live_plugin_root


@pytest.mark.parametrize("breadcrumb", [True, False])
def test_doe_box_resolves_the_doe_clone_ahead_of_a_stale_cache(tmp_path, monkeypatch, breadcrumb):
    _no_root(tmp_path, monkeypatch)
    live = _doe_box(tmp_path, monkeypatch, breadcrumb=breadcrumb)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(_stale_plugin(tmp_path)))
    assert cse.live_plugin_root() == str(live)
    env: dict[str, str] = {}
    projection = _launch(tmp_path, env)
    assert (projection.status, projection.rung, projection.root) == ("projected", "live_root", str(live))
    assert env["COORDINATOR_SKILLS_PROJECTION"] == "projected"
    assert not any("stale" in c for c in projection.candidates)


def test_non_doe_box_has_no_live_root_and_the_cache_stays_first(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    claude = tmp_path / "claude"
    claude.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    inst = cse._installer()
    monkeypatch.setattr(inst, "_registry_flat", lambda: {})
    monkeypatch.setattr(inst, "doe_evidence_values", lambda: [])
    monkeypatch.setattr(cse, "live_plugin_root", _real_live_root)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(_stale_plugin(tmp_path)))
    assert cse.live_plugin_root() == ""
    projection = _launch(tmp_path, {})
    assert (projection.status, projection.rung) == ("stale", "installed_cache")


def test_bound_root_never_falls_through_to_the_live_root(tmp_path, monkeypatch):
    _no_root(tmp_path, monkeypatch)
    live = _doe_box(tmp_path, monkeypatch, breadcrumb=True)
    projection = _launch(tmp_path, {}, plugin=_stale_plugin(tmp_path))
    assert (projection.status, projection.rung) == ("stale", "plugin_root")
    assert projection.root != str(live)
