"""The real-home tripwire fails a test that leaves an ephemeral path in a real host-home file."""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import unimatrix_test_home as uth
from coordinator_core.testing import git_setup


def _request(tmp_path, *, real_home=False):
    node = SimpleNamespace(
        nodeid="tests/test_x.py::test_leaky",
        get_closest_marker=lambda name: object() if (real_home and name == "real_home") else None,
    )
    factory = SimpleNamespace(getbasetemp=lambda: tmp_path)
    return SimpleNamespace(node=node, getfixturevalue=lambda name: factory)


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    target = tmp_path / "home" / "hooks.json"
    target.parent.mkdir()
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(uth, "real_host_home_files", lambda: (target,))
    return target


def _run(gen, mutate):
    next(gen)
    mutate()
    next(gen, None)


def test_ephemeral_path_written_fails_naming_the_test(tmp_path, fake_home):
    leak = str(tmp_path / "scripts" / "hook.py").replace("\\", "\\\\")
    with pytest.raises(AssertionError) as exc:
        _run(uth.real_home_tripwire(_request(tmp_path)), lambda: fake_home.write_text(f'{{"cmd": "{leak}"}}', encoding="utf-8"))
    assert "tests/test_x.py::test_leaky" in str(exc.value)
    assert str(fake_home) in str(exc.value)


def test_system_temp_root_written_fails(tmp_path, fake_home):
    leak = tempfile.gettempdir() + "/pytest-of-x/hook.py"
    with pytest.raises(AssertionError):
        _run(uth.real_home_tripwire(_request(tmp_path / "elsewhere")), lambda: fake_home.write_text(leak, encoding="utf-8"))


def test_peer_style_change_naming_no_ephemeral_path_passes(tmp_path, fake_home):
    other = tmp_path / "unrelated"
    gen = uth.real_home_tripwire(SimpleNamespace(
        node=_request(tmp_path).node,
        getfixturevalue=lambda name: SimpleNamespace(getbasetemp=lambda: other),
    ))
    _run(gen, lambda: fake_home.write_text('{"cmd": "C:/Users/someone/real/hook.py"}', encoding="utf-8"))


def test_peer_change_to_a_file_already_leaking_does_not_blame_this_test(tmp_path, fake_home, monkeypatch):
    monkeypatch.setattr(uth, "_SEEN_HITS", {})
    leak = str(tmp_path / "scripts" / "hook.py")
    with pytest.raises(AssertionError):
        _run(uth.real_home_tripwire(_request(tmp_path)), lambda: fake_home.write_text(leak, encoding="utf-8"))
    _run(uth.real_home_tripwire(_request(tmp_path)), lambda: fake_home.write_text(leak + "\n# peer\n", encoding="utf-8"))


def test_unchanged_file_is_never_read(tmp_path, fake_home, monkeypatch):
    with monkeypatch.context() as m:  # trap: Path.read_text is class-wide; undo before other fixtures' teardown reads real files
        m.setattr(type(fake_home), "read_text", lambda *a, **k: pytest.fail("read on steady state"))
        _run(uth.real_home_tripwire(_request(tmp_path)), lambda: None)


def test_real_home_marker_skips(tmp_path, fake_home):
    leak = str(tmp_path / "hook.py")
    _run(uth.real_home_tripwire(_request(tmp_path, real_home=True)), lambda: fake_home.write_text(leak, encoding="utf-8"))


@pytest.fixture
def fake_claude_dir(tmp_path, monkeypatch):
    target = tmp_path / "real-claude" / "settings.json"
    target.parent.mkdir()
    target.write_text('{"statusLine": "kept"}', encoding="utf-8")
    monkeypatch.setattr(uth, "real_claude_dir_files", lambda: (target,))
    monkeypatch.setattr(uth, "real_host_home_files", lambda: ())
    return target


def test_claude_dir_settings_naming_an_ephemeral_path_fails_naming_the_test(tmp_path, fake_claude_dir):
    leak = str(tmp_path / "scripts" / "statusline.py").replace("\\", "\\\\")
    with pytest.raises(AssertionError) as exc:
        _run(uth.real_home_tripwire(_request(tmp_path)), lambda: fake_claude_dir.write_text(f'{{"statusLine": "{leak}"}}', encoding="utf-8"))
    assert "tests/test_x.py::test_leaky" in str(exc.value)
    assert str(fake_claude_dir) in str(exc.value)


def test_claude_dir_settings_peer_edit_naming_no_ephemeral_path_passes(tmp_path, fake_claude_dir):
    _run(uth.real_home_tripwire(_request(tmp_path)), lambda: fake_claude_dir.write_text('{"statusLine": "other"}', encoding="utf-8"))
    _run(uth.real_home_tripwire(_request(tmp_path)), fake_claude_dir.unlink)


def test_unchanged_claude_dir_passes_and_real_home_marker_skips(tmp_path, fake_claude_dir):
    _run(uth.real_home_tripwire(_request(tmp_path)), lambda: None)
    _run(uth.real_home_tripwire(_request(tmp_path, real_home=True)), lambda: fake_claude_dir.write_text("x", encoding="utf-8"))


def test_real_claude_dir_files_track_settings_json():
    assert [p.name for p in uth.real_claude_dir_files()] == ["settings.json"]


def test_isolated_settings_home_points_claude_config_dir_at_scratch(tmp_path_factory):
    gen = uth.isolated_settings_home(tmp_path_factory)
    before = os.environ.get("CLAUDE_CONFIG_DIR")
    iso = next(gen)
    try:
        assert os.environ["CLAUDE_CONFIG_DIR"] == str(iso / "claude")
        assert uth._inside(os.environ["CLAUDE_CONFIG_DIR"], tmp_path_factory.getbasetemp())
    finally:
        next(gen, None)
    assert os.environ.get("CLAUDE_CONFIG_DIR") == before


def test_default_session_claude_dir_resolves_under_scratch_not_the_real_dir(tmp_path_factory):
    configured = os.environ["CLAUDE_CONFIG_DIR"]
    assert uth._inside(configured, tmp_path_factory.getbasetemp())
    assert not uth._inside(configured, uth._REAL_CLAUDE_DIR)
    install = Path(__file__).resolve().parents[2] / "lib" / "install" / "coordinator_install.py"
    if not install.is_file():
        pytest.skip("coordinator_install.py not in this tree")
    spec = importlib.util.spec_from_file_location("coordinator_install_claude_dir_probe", install)
    ci = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ci
    spec.loader.exec_module(ci)
    assert ci.claude_dir() == Path(configured)


def _load_installer():
    install = Path(__file__).resolve().parents[2] / "lib" / "install" / "coordinator_install.py"
    if not install.is_file():
        pytest.skip("coordinator_install.py not in this tree")
    spec = importlib.util.spec_from_file_location("coordinator_install_tripwire_probe", install)
    ci = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ci
    spec.loader.exec_module(ci)
    return ci


@pytest.fixture
def real_claude_with_statusline(tmp_path, monkeypatch):
    """A stand-in real claude dir (CLAUDE_HOME/.claude) holding the box's wired status line."""
    home = tmp_path / "real-home"
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"statusLine": {"type": "command", "command": "~/.agent-coordinator-settings/bin/statusline"}}', encoding="utf-8")
    monkeypatch.setattr(uth, "real_claude_dir_files", lambda: (settings,))
    monkeypatch.setattr(uth, "real_host_home_files", lambda: ())
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home7"))
    return settings


def _wire_status_line(ci):
    return lambda: ci.step_status_lines(ci.Ctx(answers={"status_lines": "wire"}))


def test_step_status_lines_without_claude_config_dir_isolation_fails_the_tripwire(tmp_path, monkeypatch, real_claude_with_statusline):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    ci = _load_installer()
    with pytest.raises(AssertionError) as exc:
        _run(uth.real_home_tripwire(_request(tmp_path)), _wire_status_line(ci))
    assert "tests/test_x.py::test_leaky" in str(exc.value)
    assert str(real_claude_with_statusline) in str(exc.value)
    assert "settings-home7" in real_claude_with_statusline.read_text(encoding="utf-8")


def test_step_status_lines_with_claude_config_dir_isolation_passes_the_tripwire(tmp_path, monkeypatch, real_claude_with_statusline):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "iso" / "claude"))
    ci = _load_installer()
    before = real_claude_with_statusline.read_text(encoding="utf-8")
    _run(uth.real_home_tripwire(_request(tmp_path)), _wire_status_line(ci))
    assert real_claude_with_statusline.read_text(encoding="utf-8") == before
    assert (tmp_path / "iso" / "claude" / "settings.json").is_file()


_ROOT_CONFTEST = Path(__file__).resolve().parents[3] / "conftest.py"


def _git(repo, *args):
    import subprocess  # noqa: PLC0415

    out = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.stdout.strip()


def _commit_file(repo, rel, text):
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", f"add {rel}")
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")


@pytest.fixture
def root_conftest():
    if not _ROOT_CONFTEST.is_file():
        pytest.skip("root conftest.py not in this tree")
    spec = importlib.util.spec_from_file_location("root_conftest_checkout_guard_probe", _ROOT_CONFTEST)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def ff_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    start = _commit_file(repo, "tests/test_a.py", "a\n")
    session = SimpleNamespace(config=SimpleNamespace(
        _checkout_ref_at_start="ref: refs/heads/main", args=[str(repo / "tests")], _checkout_ran_files={"tests/test_a.py"},
    ))
    return repo, start, session


def test_peer_fast_forward_touching_no_tested_path_is_benign(root_conftest, ff_repo):
    repo, start, session = ff_repo
    after = _commit_file(repo, "docs/peer.md", "p\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == []


def _stage_peer_entry(repo, rel="peer_wip/notes.md"):
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("wip\n", encoding="utf-8")
    _git(repo, "add", rel)
    return _git(repo, "write-tree")


def test_double_peer_fast_forward_with_a_peer_staged_entry_is_benign(root_conftest, ff_repo):
    repo, start, session = ff_repo
    _commit_file(repo, "docs/one.md", "1\n")
    head, _ = _commit_file(repo, "docs/two.md", "2\n")
    after = (head, _stage_peer_entry(repo))
    assert after[1] != _git(repo, "rev-parse", "HEAD^{tree}")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == []


def test_peer_staged_entry_on_a_tested_path_still_reports(root_conftest, ff_repo):
    repo, start, session = ff_repo
    head, _ = _commit_file(repo, "docs/peer.md", "p\n")
    after = (head, _stage_peer_entry(repo, "tests/test_a.py"))
    assert root_conftest._peer_fast_forward(session, repo, start, after) == ["tests/test_a.py"]


def _import_repo(repo, session):
    start = _commit_file(repo, "tests/test_b.py", "from pkg import helper\nimport pkg.sub.deep\n")
    session.config._checkout_ran_files = {"tests/test_b.py"}
    return start


def test_fast_forward_touching_a_module_a_tested_file_imports_still_reports(root_conftest, ff_repo):
    repo, _, session = ff_repo
    start = _import_repo(repo, session)
    after = _commit_file(repo, "pkg/helper.py", "x = 1\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == ["pkg/helper.py"]


def test_fast_forward_touching_a_dotted_import_still_reports(root_conftest, ff_repo):
    repo, _, session = ff_repo
    start = _import_repo(repo, session)
    after = _commit_file(repo, "pkg/sub/deep.py", "x = 1\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == ["pkg/sub/deep.py"]


def test_fast_forward_touching_an_unimported_module_is_benign(root_conftest, ff_repo):
    repo, _, session = ff_repo
    start = _import_repo(repo, session)
    after = _commit_file(repo, "pkg/unrelated.py", "x = 1\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == []


@pytest.mark.parametrize(("rel", "reported"), [("helpers/conftest.py", True), ("pkg/conftest.py", False)])
def test_a_generic_path_literal_reaches_only_the_loaders_own_ancestors(root_conftest, ff_repo, rel, reported):
    repo, _, session = ff_repo
    _commit_file(repo, "helpers/loader.py", "import runpy\nrunpy.run_path(HERE / 'conftest.py')\n")
    start = _commit_file(repo, "tests/test_c.py", "from helpers import loader\n")
    session.config._checkout_ran_files = {"tests/test_c.py"}
    after = _commit_file(repo, rel, "x = 1\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == ([rel] if reported else [])


def test_fast_forward_touching_a_tested_path_still_reports(root_conftest, ff_repo):
    repo, start, session = ff_repo
    after = _commit_file(repo, "tests/test_a.py", "changed\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == ["tests/test_a.py"]


@pytest.mark.parametrize("rel", ["conftest.py", "tests/conftest.py"])
def test_fast_forward_touching_an_applying_conftest_still_reports(root_conftest, ff_repo, rel):
    repo, start, session = ff_repo
    after = _commit_file(repo, rel, "x = 1\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == [rel]


def test_fast_forward_touching_a_conftest_of_an_unrelated_directory_is_benign(root_conftest, ff_repo):
    repo, start, session = ff_repo
    after = _commit_file(repo, "pkg/conftest.py", "x = 1\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == []


@pytest.mark.parametrize("rel", ["tests/unrun.py", "pkg/conftest.py"])
def test_unknown_run_files_fall_back_to_args_and_say_so(root_conftest, ff_repo, capsys, rel):
    repo, start, session = ff_repo
    session.config._checkout_ran_files = set()
    after = _commit_file(repo, rel, "x = 1\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == [rel]
    assert "files the session ran are unknown" in capsys.readouterr().err


def test_unknown_run_files_with_a_root_arg_count_every_path(root_conftest, ff_repo):
    repo, start, session = ff_repo
    session.config._checkout_ran_files = set()
    session.config.args = [str(repo)]
    after = _commit_file(repo, "docs/peer.md", "p\n")
    assert root_conftest._peer_fast_forward(session, repo, start, after) == ["docs/peer.md"]


def test_non_fast_forward_move_still_reports(root_conftest, ff_repo):
    repo, start, session = ff_repo
    diverged = _commit_file(repo, "docs/one.md", "1\n")
    _git(repo, "reset", "-q", "--hard", start[0])
    after = _commit_file(repo, "docs/two.md", "2\n")
    assert root_conftest._peer_fast_forward(session, repo, diverged, after) is None


def test_fast_forward_with_index_ahead_of_head_still_reports(root_conftest, ff_repo):
    repo, start, session = ff_repo
    after = _commit_file(repo, "docs/peer.md", "p\n")
    assert root_conftest._peer_fast_forward(session, repo, start, (after[0], "0" * 40)) is None


def test_branch_switch_still_reports(root_conftest, ff_repo):
    repo, start, session = ff_repo
    after = _commit_file(repo, "docs/peer.md", "p\n")
    session.config._checkout_ref_at_start = "ref: refs/heads/other"
    assert root_conftest._peer_fast_forward(session, repo, start, after) is None


def test_real_host_home_files_cover_every_host_file():
    files = uth._real_host_home_files()
    assert {"hooks.json", "config.toml", "plugins.json", "config.json", "unimatrix-peer-doctrine.md", "authorized_keys"} <= {p.name for p in files}
    assert any(p.name == "coordinator.json" and p.parent.name == "hooks" for p in files)
    assert any(p.name == "settings.json" and p.parent.name == "antigravity-cli" for p in files)
