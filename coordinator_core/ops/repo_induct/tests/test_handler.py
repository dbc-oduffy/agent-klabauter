import pytest

from coordinator_core import ipc
from coordinator_core.authz.classification import OpClass, classify
from coordinator_core.ops import repo_setup
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.ops.repo_induct import _index, handler
from coordinator_core.ops.repo_induct._contract import make_step

KEY = "repos.fifa_main"


@pytest.fixture
def box(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    (settings / "machine-local").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    for var in ("MACHINE_LOCAL_REGISTRY_DIR", "MACHINE_LOCAL_IMPL", "MACHINE_LOCAL_REPOS_FIFA_MAIN"):
        monkeypatch.delenv(var, raising=False)
    plugin = tmp_path / "plugin"
    tdir = plugin / "skills" / "repo-setup" / "templates"
    tdir.mkdir(parents=True)
    (tdir / "CLAUDE.md.template").write_text("# {{PROJECT_NAME}}\n{{PROJECT_TYPE}}\n", encoding="utf-8")
    monkeypatch.setattr(repo_setup, "_plugin_root", lambda: plugin)
    root = tmp_path / "work" / "fifa_main"
    (root / ".git").mkdir(parents=True)
    calls = []

    def fake_index(r, key, **kw):
        calls.append((str(r), key))
        return make_step(_index.STEP, "done", "state=launched")

    monkeypatch.setattr(handler._index, "index_step", fake_index)
    return root, calls


def _params(root):
    return {"root": str(root), "repo_key": KEY, "project_type": "web-dev"}


def test_runs_steps_in_order_and_is_ok(box):
    root, calls = box
    out = handler.handle(_params(root))
    assert out["ok"] is True
    assert [s["step"] for s in out["steps"]] == [
        "register_repo_key",
        "receiver_inbox",
        "agents_md",
        "coordinator_local_md",
        "index",
    ]
    assert (root / "AGENTS.md").is_file()
    assert not (root / "CLAUDE.md").exists()
    assert calls == [(str(root), KEY)]


def test_second_call_performs_nothing(box):
    root, _ = box
    handler.handle(_params(root))
    again = handler.handle(_params(root))
    steps = {s["step"]: s["status"] for s in again["steps"]}
    assert again["ok"] is True
    assert {k: v for k, v in steps.items() if k != "index"} == {
        "register_repo_key": "skipped",
        "receiver_inbox": "skipped",
        "agents_md": "skipped",
        "coordinator_local_md": "skipped",
    }


def test_any_failed_step_makes_ok_false(box, tmp_path):
    root, _ = box
    handler.handle(_params(root))
    other = tmp_path / "work" / "other"
    (other / ".git").mkdir(parents=True)
    out = handler.handle(_params(other))
    assert out["ok"] is False
    assert out["steps"][0]["status"] == "failed"
    assert [s["step"] for s in out["steps"]] == ["register_repo_key", "receiver_inbox"]
    assert not (other / "AGENTS.md").exists()


@pytest.mark.parametrize("root", ["rel/path", r"\rel\path", r"C:rel\path"])
def test_relative_root_is_refused_before_any_step(box, monkeypatch, root):
    def unexpected_step(*args):
        pytest.fail("induction step ran for a relative root")

    monkeypatch.setattr(handler._register, "register_and_route", unexpected_step)
    monkeypatch.setattr(handler._doctrine_fill, "fill_doctrine", unexpected_step)
    monkeypatch.setattr(handler._index, "index_step", unexpected_step)

    assert handler.handle(_params(root)) == {
        "ok": False,
        "steps": [
            make_step("register_repo_key", "failed", "root must be an absolute path"),
            make_step("receiver_inbox", "failed", "not attempted: register_repo_key failed"),
        ],
    }


@pytest.mark.parametrize("bad", [KEY + "\n", "repos.", "repos.A", "repos.a/../b", "other.x", 5])
def test_malformed_repo_key_is_refused_before_any_step(box, bad):
    root, calls = box
    with pytest.raises(ValueError):
        handler.handle({"root": str(root), "repo_key": bad, "project_type": "web-dev"})
    assert calls == []
    assert not (root / "AGENTS.md").exists()


def test_dispatch_through_registry(box):
    assert "repo.induct" in OP_MODULE_MAP
    assert ipc._REGISTRY["repo.induct"] is handler.handle


def test_classified_mutating():
    assert classify("repo.induct") == OpClass.MUTATING
