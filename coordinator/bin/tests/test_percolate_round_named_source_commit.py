"""A percolate round publishes a named committed source ref (default HEAD), never the working tree."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.testing.home_sandbox import sandbox_home

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BIN = Path(__file__).resolve().parent.parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def round_mod():
    return _load("_pr_named_source_round", "percolate-round.py")


@pytest.fixture(scope="module")
def publish_mod():
    return _load("_pr_named_source_publish", "publish.py")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "mod.py").write_text("committed v1\n", encoding="utf-8")
    _git(root, "add", "mod.py")
    _git(root, "commit", "-q", "-m", "v1")
    first = _git(root, "rev-parse", "HEAD")
    (root / "mod.py").write_text("committed v2\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "v2")
    (root / "mod.py").write_text("DIRTY half-written edit\n", encoding="utf-8")
    (root / "untracked.py").write_text("never committed\n", encoding="utf-8")
    return root, first


def test_default_head_ships_committed_content_not_the_dirty_tree(publish_mod, repo, monkeypatch):
    root, _first = repo
    monkeypatch.setattr(publish_mod, "_source_ref_override", "")
    monkeypatch.setattr(publish_mod, "_MATERIALIZED_REF_CACHE", {})
    pins: dict = {}
    sha = publish_mod._round_pin_source_sha(root, pins)
    shadow = publish_mod._git_materialize_ref(root, ref=sha)

    assert sha == _git(root, "rev-parse", "HEAD")
    assert (shadow / "mod.py").read_text(encoding="utf-8").replace("\r\n", "\n") == "committed v2\n"
    assert not (shadow / "untracked.py").exists()


def test_named_ref_ships_that_commit_and_the_stamp_names_it(publish_mod, round_mod, repo, monkeypatch):
    root, first = repo
    # --commit names agent-klabauter's own commit, so it pins only rows sourced from the engine's toplevel
    # (3c9871f946); the fixture repo stands in for that toplevel here.
    monkeypatch.setattr(
        publish_mod, "_engine_toplevel_key", lambda: str(Path(_git(root, "rev-parse", "--show-toplevel")))
    )
    monkeypatch.setattr(publish_mod, "_source_ref_override", first)
    monkeypatch.setattr(publish_mod, "_MATERIALIZED_REF_CACHE", {})
    sha = publish_mod._round_pin_source_sha(root, {})
    shadow = publish_mod._git_materialize_ref(root, ref=sha)

    assert sha == first
    assert (shadow / "mod.py").read_text(encoding="utf-8").replace("\r\n", "\n") == "committed v1\n"
    assert not (shadow / "untracked.py").exists()
    assert round_mod._source_sha_suffix(sha) == f" [source-head {first[:12]}]"


def test_round_pins_remote_tip_before_delegating(round_mod, repo, tmp_path, monkeypatch):
    origin, old = repo
    _git(origin, "branch", "release/stamp", old)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(origin), str(clone))
    # Make the advertised commit absent from the clone as well as absent from its tracking ref.
    (origin / "next.txt").write_text("next", encoding="utf-8")
    _git(origin, "add", "next.txt")
    _git(origin, "commit", "-qm", "advance source")
    current = _git(origin, "rev-parse", "HEAD")
    _git(origin, "branch", "-f", "release/stamp", current)
    assert _git(clone, "rev-parse", "origin/release/stamp") == old
    monkeypatch.setattr(round_mod, "_resolve_percolate_root", lambda _: str(tmp_path))
    monkeypatch.setattr(round_mod, "_branch0_gate", lambda *_: str(clone))
    monkeypatch.setattr(
        round_mod, "_commit_clone_module",
        lambda: SimpleNamespace(is_commit_clone=lambda _: False, source_repo_root=lambda root: root),
    )
    delegated = []
    monkeypatch.setattr(round_mod, "_delegate_to_commit_clone", lambda argv, sha, *_: delegated.append((argv, sha)) or 0)

    assert round_mod.main(["mirror", "--source-ref", "origin/release/stamp"]) == 0

    [(argv, sha)] = delegated
    assert sha == round_mod._build_parser().parse_args(argv).source_ref == current
    assert _git(clone, "rev-parse", f"{current}^{{commit}}") == current
    assert _git(clone, "rev-parse", "origin/release/stamp") == current

    _git(origin, "branch", "-D", "release/stamp")
    delegated.clear()
    assert round_mod.main(["mirror", "--source-ref=refs/remotes/origin/release/stamp"]) != 0
    assert not delegated


@pytest.fixture
def two_repos(tmp_path):
    """An engine stand-in repo and a non-engine target source repo; the target's first sha is no object in the engine."""
    engine = tmp_path / "engine"
    target = tmp_path / "target"
    for root, text in ((engine, "engine\n"), (target, "target v1\n")):
        root.mkdir()
        _git(root, "init", "-q")
        (root / "f.txt").write_text(text, encoding="utf-8")
        _git(root, "add", "f.txt")
        _git(root, "commit", "-q", "-m", "c1")
    target_first = _git(target, "rev-parse", "HEAD")
    (target / "f.txt").write_text("target v2\n", encoding="utf-8")
    _git(target, "commit", "-q", "-am", "c2")
    return engine, target, target_first


def _row(source_dir: Path):
    return SimpleNamespace(source_dir=source_dir)


def _engine_pinned_to_its_head(publish_mod, engine, monkeypatch):
    top = str(Path(_git(engine, "rev-parse", "--show-toplevel")))
    monkeypatch.setattr(publish_mod, "_engine_toplevel_key", lambda: top)
    monkeypatch.setattr(publish_mod, "_source_ref_override", _git(engine, "rev-parse", "HEAD"))
    return top


def test_source_ref_pins_the_non_engine_targets_repo_and_the_engine_stays_at_its_head(
    publish_mod, two_repos, monkeypatch
):
    engine, target, target_first = two_repos
    _engine_pinned_to_its_head(publish_mod, engine, monkeypatch)
    pins = publish_mod._resolve_target_source_ref([_row(target)], target_first)
    monkeypatch.setattr(publish_mod, "_SOURCE_REF_PINS", pins)
    round_pins: dict = {}

    assert publish_mod._round_pin_source_sha(target, round_pins) == target_first
    assert publish_mod._round_pin_source_sha(engine, round_pins) == _git(engine, "rev-parse", "HEAD")


def test_without_a_target_pin_a_foreign_root_resolves_head_not_the_ref(publish_mod, two_repos, monkeypatch):
    engine, target, target_first = two_repos
    _engine_pinned_to_its_head(publish_mod, engine, monkeypatch)
    monkeypatch.setattr(publish_mod, "_SOURCE_REF_PINS", {})

    assert publish_mod._round_pin_source_sha(target, {}) == _git(target, "rev-parse", "HEAD")


def test_a_source_ref_that_is_no_object_in_the_target_repo_refuses(publish_mod, two_repos):
    _engine, target, _first = two_repos
    with pytest.raises(RuntimeError, match="not a commit in the target source repo"):
        publish_mod._resolve_target_source_ref([_row(target)], "f" * 40)


def test_an_unheld_ref_refusal_names_each_row_and_its_toplevel(publish_mod, two_repos):
    engine, target, _first = two_repos
    rows = [SimpleNamespace(name="row-a", source_dir=engine), SimpleNamespace(name="row-b", source_dir=target)]
    with pytest.raises(RuntimeError) as exc:
        publish_mod._resolve_target_source_ref(rows, "f" * 40)
    text = str(exc.value)
    assert f"row-a -> {Path(_git(engine, 'rev-parse', '--show-toplevel'))}" in text
    assert f"row-b -> {Path(_git(target, 'rev-parse', '--show-toplevel'))}" in text


def test_a_ref_held_by_one_of_two_row_repos_pins_only_that_repo(publish_mod, two_repos):
    engine, target, target_first = two_repos
    rows = [SimpleNamespace(name="row-a", source_dir=engine), SimpleNamespace(name="row-b", source_dir=target)]
    pins = publish_mod._resolve_target_source_ref(rows, target_first)
    assert list(pins.values()) == [target_first]


def test_a_sha_of_another_repo_refuses_for_the_target(publish_mod, two_repos):
    engine, target, _first = two_repos
    with pytest.raises(RuntimeError):
        publish_mod._resolve_target_source_ref([_row(target)], _git(engine, "rev-parse", "HEAD"))


class _RecordingPublish:
    def __init__(self):
        self.override_seen = None

    def _round_pin_source_sha(self, root, pinned):
        self.override_seen = self._source_ref_override
        return "abc123"

    def _field7_declaration_check(self, pinned_sha=None):
        return True, "", None


def test_field7_preflight_pins_a_resolved_sha_of_the_checked_repo_never_the_raw_ref(
    round_mod, publish_mod, two_repos, monkeypatch
):
    engine, target, target_first = two_repos
    publish = _RecordingPublish()
    publish._resolve_round_commit = publish_mod._resolve_round_commit
    monkeypatch.setattr(round_mod, "_sibling_cli", lambda script: publish)
    monkeypatch.setattr(round_mod, "_live_repo_root", lambda: engine)

    round_mod._field7_preflight("row", target_first)
    assert publish.override_seen == ""

    engine_head = _git(engine, "rev-parse", "HEAD")
    round_mod._field7_preflight("row", engine_head[:10])
    assert publish.override_seen == engine_head


def test_a_agent_klabauter_only_ref_refuses_for_a_non_agent_klabauter_target(publish_mod, two_repos):
    engine, target, _first = two_repos
    engine_only = _git(engine, "rev-parse", "HEAD")
    with pytest.raises(RuntimeError, match="not a commit in the target source repo"):
        publish_mod._resolve_target_source_ref([_row(target)], engine_only, engine_holds=True)


def test_a_bad_ref_refuses_when_no_target_has_a_toplevel_unless_the_engine_holds_it(publish_mod, tmp_path):
    bare = tmp_path / "not-a-repo"
    bare.mkdir()
    with pytest.raises(RuntimeError, match="not a commit in the target source repo"):
        publish_mod._resolve_target_source_ref([_row(bare)], "f" * 40)
    assert publish_mod._resolve_target_source_ref([_row(bare)], "f" * 40, engine_holds=True) == {}


@pytest.fixture
def main_world(publish_mod, two_repos, monkeypatch):
    """`_main` driven in-process on one row sourced from the non-engine target repo."""
    engine, target, target_first = two_repos
    publish_mod._bootstrap_engine()
    monkeypatch.setattr(publish_mod, "_REPO_ROOT", engine)
    monkeypatch.setattr(publish_mod, "_resolve_percolate_root_and_rung", lambda override=None: (engine, "test"))
    monkeypatch.setattr(publish_mod, "_committed_portable_targets_file", lambda setup_dir: None)
    monkeypatch.setattr(publish_mod, "_load_rows", lambda *a, **k: ["row"])
    monkeypatch.setattr(publish_mod, "parse_target_row", lambda row: _row(target))
    monkeypatch.setattr(publish_mod, "_assert_klabauter_parity_group_ordering", lambda rows: False)
    for name, value in (
        ("_SOURCE_REF_PINS", {}),
        ("_source_ref_override", ""),
        ("_source_ref_explicit", False),
        ("_PERCOLATE_ROOT_OVERRIDE", None),
    ):
        monkeypatch.setattr(publish_mod, name, value)
    return engine, target, target_first


def test_main_refuses_a_ref_no_target_source_repo_holds_before_any_publish_work(publish_mod, main_world, capsys):
    assert publish_mod._main(["--dry-run", "--source-ref", "f" * 40]) == 1
    assert "not a commit in the target source repo" in capsys.readouterr().err


def test_main_refuses_a_agent_klabauter_only_ref_for_a_non_agent_klabauter_target(publish_mod, main_world, capsys):
    engine, _target, _first = main_world
    assert publish_mod._main(["--dry-run", "--source-ref", _git(engine, "rev-parse", "HEAD")]) == 1
    assert "not a commit in the target source repo" in capsys.readouterr().err


def test_main_admits_the_targets_own_ref_past_the_refusal(publish_mod, main_world, capsys):
    _engine, _target, first = main_world
    publish_mod._main(["--dry-run", "--source-ref", first])
    assert "not a commit in the target source repo" not in capsys.readouterr().err
    assert publish_mod._SOURCE_REF_PINS


def test_round_cli_accepts_source_ref_and_defaults_to_none(round_mod):
    parser = round_mod._build_parser()
    assert parser.parse_args(["row"]).source_ref is None
    assert parser.parse_args(["row", "--source-ref", "abc123"]).source_ref == "abc123"



def test_shipped_engine_ref_beats_live_toplevel_pin(publish_mod, repo, tmp_path, monkeypatch):
    source, _ = repo
    engine = source / "coordinator_core"
    engine.mkdir()
    payload = engine / "payload.py"
    payload.write_text("shipped = True\n", encoding="utf-8")
    _git(source, "add", "coordinator_core")
    _git(source, "commit", "-qm", "shipped source")
    shipped = _git(source, "rev-parse", "HEAD")
    payload.write_text("shipped = False\n", encoding="utf-8")
    _git(source, "commit", "-qam", "live source")
    live = _git(source, "rev-parse", "HEAD")
    toplevel = _git(source, "rev-parse", "--show-toplevel")
    monkeypatch.setattr(publish_mod, "_source_ref_explicit", True)
    monkeypatch.setattr(publish_mod, "_SOURCE_REF_PINS", {toplevel: shipped})
    pins = {toplevel: live}
    dest = tmp_path / "mirror"
    target = SimpleNamespace(source_dir=engine, dest_dir=dest / engine.name)

    writes = publish_mod._engine_row_derived_writes(target, dest, pins, tmp_path / "derived")

    assert live != shipped
    assert writes["coordinator_core/_engine_stamp"].read_bytes() == f"sha:{shipped}\n".encode()
    assert writes["coordinator_core/_engine_source_head"].read_bytes() == f"sha:{shipped}\n".encode()
    assert pins[toplevel] == shipped


def test_final_push_checks_committed_stamp_then_pins_exact_commit(round_mod, publish_mod, tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "-q", "--bare")
    dest = tmp_path / "mirror"
    dest.mkdir()
    _git(dest, "init", "-q", "-b", "candidate")
    _git(dest, "remote", "add", "origin", str(remote))

    stamp_rel = "coordinator_core/_engine_stamp"
    stamp = dest / stamp_rel
    stamp.parent.mkdir()
    stale = b"sha:7cb084f0b94e4257480a15ffe08a6622f955b4fb\n"
    shipped = "2d248e7e683d5ad631b8a1b971a71b4f28119902"
    correct = f"sha:{shipped}\n".encode()
    stamp.write_bytes(stale)
    _git(dest, "add", ".")
    _git(dest, "commit", "-qm", "previous mirror")
    _git(dest, "push", "-qu", "origin", "candidate")
    old_remote = _git(remote, "rev-parse", "refs/heads/candidate")

    manifest = dest / publish_mod._EXPECTED_MANIFEST_REL
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({
        "schema": 1, "source_head": shipped,
        "paths": {stamp_rel: publish_mod._blob_sha1(correct)},
    }), encoding="utf-8")
    _git(dest, "add", ".")
    _git(dest, "commit", "-qm", "incorrect final tree")
    incorrect = _git(dest, "rev-parse", "HEAD")
    stamp.write_bytes(correct)
    refused = round_mod._push_dest(str(dest))
    assert refused.returncode != 0
    assert stamp_rel in refused.stderr
    assert _git(remote, "rev-parse", "refs/heads/candidate") == old_remote

    _git(dest, "commit", "-qam", "corrected final tree")
    verified = _git(dest, "rev-parse", "HEAD")
    original_run = round_mod._run

    def move_branch_before_push(argv, **kwargs):
        if "push" in argv:
            _git(dest, "update-ref", "refs/heads/candidate", incorrect)
        return original_run(argv, **kwargs)

    monkeypatch.setattr(round_mod, "_run", move_branch_before_push)
    pushed = round_mod._push_dest(str(dest))
    assert pushed.returncode == 0, pushed.stderr
    assert _git(dest, "rev-parse", "HEAD") == incorrect
    assert _git(remote, "rev-parse", "refs/heads/candidate") == verified


@pytest.mark.parametrize("fault", [None, "stale-stamp", "stale-door", "stale-windowless", "missing-windowless", "missing", "malformed", "carried-stale"])
def test_no_commit_inner_cannot_bypass_outer_tree_fence(
    round_mod, publish_mod, tmp_path, monkeypatch, capfd, fault
):
    sandbox_home(monkeypatch, tmp_path / "home")
    source = tmp_path / "source"
    mirror = tmp_path / "mirror"
    remote = tmp_path / "remote.git"
    scratch = tmp_path / "round"
    for path in (source, mirror, remote, scratch):
        path.mkdir()
    _git(source, "init", "-q")
    engine = source / "coordinator_core"
    engine.mkdir()
    engine_file = engine / "engine.py"
    engine_file.write_text("version = 1\n", encoding="utf-8")
    _git(source, "add", ".")
    _git(source, "commit", "-qm", "shipped engine")
    shipped = _git(source, "rev-parse", "HEAD")
    engine_file.write_text("version = 2\n", encoding="utf-8")
    _git(source, "commit", "-qam", "live checkout")
    live = _git(source, "rev-parse", "HEAD")
    assert shipped != live

    _git(remote, "init", "-q", "--bare")
    _git(mirror, "init", "-q", "-b", "candidate")
    _git(mirror, "config", "user.name", "test")
    _git(mirror, "config", "user.email", "test@example.invalid")
    _git(mirror, "remote", "add", "origin", str(remote))
    stamp_rel = "coordinator_core/_engine_stamp"
    stamp = mirror / stamp_rel
    stamp.parent.mkdir()
    stale = b"sha:7cb084f0b94e4257480a15ffe08a6622f955b4fb\n"
    expected_rel = publish_mod._EXPECTED_MANIFEST_REL
    images = [f"{publish_mod._DOOR_DIR_REL}/{name}" for name in ("door.exe", "door-w.exe")]
    door_rel, windowless_rel = [f"{image}.provenance.json" for image in images]
    expected = mirror / expected_rel
    expected_stamp = f"sha:{_git(source, 'log', '-1', '--format=%H', shipped, '--', 'coordinator_core/', 'coordinator/')}"
    door_blobs = {}
    for image_rel in images:
        image = f"fixture image: {image_rel}".encode()
        door_blobs[image_rel] = image
        door_blobs[f"{image_rel}.provenance.json"] = json.dumps({
            "engine_stamp": expected_stamp, "image_sha256": hashlib.sha256(image).hexdigest(),
        }).encode()

    def make_manifest(artifacts):
        files = {stamp_rel: f"{expected_stamp}\n".encode(), **artifacts}
        return json.dumps({
            "schema": 1, "source_head": shipped,
            "paths": {rel: publish_mod._blob_sha1(data) for rel, data in files.items()},
        }).encode()

    manifest_payload = make_manifest(door_blobs)
    stamp.write_bytes(stale)
    if fault == "carried-stale":
        expected.parent.mkdir()
        expected.write_bytes(manifest_payload)
    _git(mirror, "add", ".")
    _git(mirror, "commit", "-qm", "previous mirror")
    _git(mirror, "push", "-qu", "origin", "candidate")
    previous = _git(mirror, "rev-parse", "HEAD")
    source_key = str(Path(_git(source, "rev-parse", "--show-toplevel")))
    monkeypatch.setattr(publish_mod, "_source_ref_explicit", True)
    monkeypatch.setattr(publish_mod, "_SOURCE_REF_PINS", {source_key: shipped})

    round_mod._bootstrap_engine()
    from coordinator_core.percolate.manifest import write_manifest

    real_run = round_mod._run
    real_sibling = round_mod._sibling_cli

    def run_with_measured_inner(argv, **kwargs):
        if len(argv) < 2 or argv[1] != str(round_mod._PUBLISH):
            return real_run(argv, **kwargs)
        assert "--no-commit" in argv
        assert argv[argv.index("--source-ref") + 1] == shipped
        if fault is None:
            assert argv[argv.index("--door-prebuilt") + 1] == str((tmp_path / "prebuilt").resolve())
            assert argv[argv.index("--door-prebuilt-sha256") + 1] == "a" * 64
        target = SimpleNamespace(source_dir=engine, dest_dir=stamp.parent)
        writes = publish_mod._engine_row_derived_writes(target, mirror, {}, scratch / "derived")
        stamp.write_bytes(writes[stamp_rel].read_bytes())
        assert publish_mod._round_engine_stamp(target, {}) == expected_stamp
        staged_doors = dict(door_blobs)
        if fault == "stale-windowless":
            record = json.loads(staged_doors[windowless_rel])
            record["engine_stamp"] = stale.decode().strip()
            staged_doors[windowless_rel] = json.dumps(record).encode()
        elif fault == "missing-windowless":
            del staged_doors[windowless_rel]
        for rel, data in staged_doors.items():
            artifact = mirror / rel
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_bytes(data)
        expected.parent.mkdir(exist_ok=True)
        expected.write_bytes(make_manifest(staged_doors))
        paths = frozenset({stamp_rel, expected_rel, *staged_doors})
        changed = paths - {expected_rel} if fault == "carried-stale" else paths
        report = round_mod._RoundManifest(
            round_id="test", source_sha=shipped, stamp_source_head=live,
            stamp_shipped_head=shipped, added_or_updated=changed, declared_payload=paths,
        )
        write_manifest(report, round_mod._default_manifest_path(mirror, ""))
        return subprocess.CompletedProcess(argv, 0, "", "")

    def run_step(script, argv):
        if argv[0] == "scan-secrets":
            if fault in ("stale-stamp", "carried-stale"):
                stamp.write_bytes(stale)
            elif fault == "stale-door":
                (mirror / door_rel).write_text(
                    json.dumps({"engine_stamp": stale.decode().strip()}), encoding="utf-8"
                )
            elif fault == "missing":
                expected.unlink()
            elif fault == "malformed":
                expected.write_text("{", encoding="utf-8")
            payload = {"schema": "scan-secrets.v1", "counts": {"high": 0, "medium_informational": 0,
                       "medium_gating": 0, "low": 0}, "render": "none"}
        elif argv[0] == "parse-dryrun":
            payload = {"gates": {"step3_gate_fires": False}}
        else:
            assert argv[0] == "inverse-drift"
            return subprocess.CompletedProcess(argv, 0, "anchor_mode: 30day-fallback\n", "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    monkeypatch.setattr(round_mod, "_run", run_with_measured_inner)
    monkeypatch.setattr(round_mod, "_run_step", run_step)
    monkeypatch.setattr(round_mod, "_sibling_cli", lambda path: publish_mod if path == round_mod._PUBLISH else real_sibling(path))
    monkeypatch.setattr(round_mod, "_wiki_seed_mismatch", lambda *args: None)
    monkeypatch.setattr(round_mod, "_resolve_central_state", lambda: None)
    monkeypatch.setattr(round_mod, "_publisher_head", lambda: shipped, raising=False)
    monkeypatch.setattr(round_mod._publish_slot, "slot_remote", lambda repo_root: None)
    argv = ["mirror", "--source-ref", shipped]
    if fault is None:
        argv += ["--door-prebuilt", str(tmp_path / "prebuilt"), "--door-prebuilt-sha256", "a" * 64]
    if fault == "carried-stale":
        argv.append("--no-publish")
    args = round_mod._build_parser().parse_args(argv)
    rc = round_mod._cmd_round_default(
        args, "mirror", str(tmp_path), str(source), str(mirror), scratch
    )
    if fault:
        assert rc != 0
        capture = capfd.readouterr()
        diagnostic = {"stale-stamp": stamp_rel, "stale-door": door_rel,
                      "carried-stale": stamp_rel, "stale-windowless": windowless_rel,
                      "missing-windowless": windowless_rel}.get(fault, expected_rel)
        assert diagnostic in capture.err
        assert "percolate-round mirror — FAIL" in capture.out
        assert diagnostic in capture.out
        assert "push:   skipped" in capture.out
        assert _git(mirror, "rev-parse", "HEAD") == previous
        assert _git(remote, "rev-parse", "refs/heads/candidate") == previous
    else:
        assert rc == 0, capfd.readouterr().err
        remote_sha = _git(remote, "rev-parse", "refs/heads/candidate")
        assert remote_sha == _git(mirror, "rev-parse", "HEAD") != previous
        assert _git(mirror, "show", f"{remote_sha}:{stamp_rel}") == expected_stamp
        for rel in (door_rel, windowless_rel):
            provenance = json.loads(_git(mirror, "show", f"{remote_sha}:{rel}"))
            assert provenance["engine_stamp"] == expected_stamp
        manifest = json.loads(_git(mirror, "show", f"{remote_sha}:{expected_rel}"))
        assert manifest["paths"][stamp_rel] == publish_mod._blob_sha1(f"{expected_stamp}\n".encode())
        assert f"Publisher-Head: {shipped}" in _git(mirror, "show", "-s", "--format=%B", remote_sha)
