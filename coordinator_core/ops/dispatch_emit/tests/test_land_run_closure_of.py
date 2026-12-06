"""land_run closure_of mode: verify HEAD plus the closure, grow on a missing peer import, land one joint commit."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, halted_run_landed, halted_withheld_index
from coordinator_core.ops.dispatch_emit import land_run_closure as closure_mode
from coordinator_core.ops.dispatch_emit import land_run_contract as contract
from coordinator_core.ops.dispatch_emit import land_run_joint as joint
from coordinator_core.ops.dispatch_emit import landing_closure
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

A = "ask-20261121T100000-aaaaaa"
B = "ask-20261121T101000-bbbbbb"
C = "ask-20261121T102000-cccccc"
D = "ask-20261121T103000-dddddd"
FILES = {
    A: ("pkg/a.py", "from pkg.b import fb\n\n\ndef fa():\n    return fb()\n"),
    B: ("pkg/b.py", "from pkg.c import fc\n\n\ndef fb():\n    return fc()\n"),
    C: ("pkg/c.py", "def fc():\n    return 1\n"),
    D: ("pkg/d.py", "def fd():\n    return 4\n"),
}


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, input=stdin, **no_console_creationflags(),
    )
    return done.stdout.decode("utf-8")


def _blob(repo: Path, text: str) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=text.encode("utf-8")).strip()


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "t")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "t@t")
    monkeypatch.setattr(halted_run_landed, "_launch", lambda root, run_id: True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "pkg/__init__.py").write_text("", encoding="utf-8", newline="\n")
    (root / "other.py").write_text("o0\n", encoding="utf-8", newline="\n")
    _git(root, "add", "--", "pkg/__init__.py", "other.py")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _halt(root: Path, run_id: str) -> None:
    """A halted co_tenant_dependency run whose own delta is its one new file, left uncommitted in the tree."""
    path, text = FILES[run_id]
    rd = root / "state/warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    head = _git(root, "rev-parse", "HEAD").strip()
    halted_run.write_halt_marker(rd, halted="co_tenant_dependency", sizing_rel=None, run_base_sha=head)
    halted_run.record_withheld(rd, {path: "hunks"})
    blob = _blob(root, text)
    (rd / "kept.json").write_text(json.dumps({"chunks": {"X1": {"paths": {path: blob}}, "plan_gate": None}}), encoding="utf-8")
    (rd / "manifest.json").write_text(json.dumps({"write_baseline": {path: None}}), encoding="utf-8")
    (rd / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": {path: {"blob": blob}}}), encoding="utf-8")
    (rd / "withheld-prints.json").write_text(json.dumps({path: blob}), encoding="utf-8")
    halted_withheld_index.add_run(root, run_id, [path])
    (root / path).write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def chain(repo, monkeypatch):
    """Halted A -> B -> C (each imports a symbol only the next run's own delta holds) plus an unrelated halted D."""
    for run_id in (A, B, C, D):
        _halt(repo, run_id)
    (repo / "other.py").write_text("o0\nPEER-HUNK\n", encoding="utf-8", newline="\n")
    owners = {FILES[r][0]: [r] for r in FILES}
    monkeypatch.setattr(
        landing_closure, "_owner_state",
        lambda root, path, seed: ([r for r in owners.get(path, []) if r != seed], []),
    )
    return repo


class Legs:
    """Scripted `_leg` outcomes; records each call's union and member ids."""

    def __init__(self, script: list) -> None:
        self.script, self.calls = list(script), []

    def __call__(self, root, label, union, seeds, members):
        self.calls.append({"union": list(union), "members": list(members)})
        return self.script.pop(0) if self.script else ("green", (), "ok")


@pytest.fixture
def seeded(monkeypatch):
    """Give every closure a test seed so the leg runs; the real seed selection is the joint landing's own."""
    from coordinator_core.ops.dispatch_emit import landing_reach

    monkeypatch.setattr(landing_reach, "seeds_for_landing", lambda root, union: ["tests/test_x.py"])


def _legs(monkeypatch, script: list) -> Legs:
    legs = Legs(script)
    monkeypatch.setattr(joint, "_leg", legs)
    return legs


def _commit_files(repo: Path, sha: str) -> set:
    names = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).split()
    return {n for n in names if not n.startswith("state/warp/")}


def _land(repo: Path, run_id: str) -> dict:
    return closure_mode.land(repo, repo, {"closure_of": run_id})


def test_closure_of_a_lands_one_commit_for_a_b_c_and_no_peer_hunk(chain, seeded, monkeypatch):
    legs = _legs(monkeypatch, [])
    reply = _land(chain, A)
    assert reply["committed"] is True and not reply["partial"], reply
    assert reply["runs"] == [A, B, C] and reply["closure_of"] == A
    sha = reply["sha"]
    message = _git(chain, "log", "-1", "--format=%B", sha)
    assert all(f"Joint-Land: {run_id}" in message for run_id in (A, B, C)) and f"Joint-Land: {D}" not in message
    assert _commit_files(chain, sha) == {"pkg/a.py", "pkg/b.py", "pkg/c.py"}
    for run_id in (A, B, C):
        path, text = FILES[run_id]
        assert _git(chain, "show", f"{sha}:{path}").replace("\r\n", "\n") == text
    assert "PEER-HUNK" not in _git(chain, "show", f"{sha}:other.py")
    assert _git(chain, "ls-tree", sha, "pkg/d.py").strip() == ""
    assert len(legs.calls) == 1 and legs.calls[0]["members"] == [A, B, C]


def test_a_single_run_with_no_uncommitted_imports_lands_its_own_delta_alone(repo, seeded, monkeypatch):
    _halt(repo, C)
    monkeypatch.setattr(landing_closure, "_owner_state", lambda root, path, seed: ([], []))
    legs = _legs(monkeypatch, [])
    reply = _land(repo, C)
    assert reply["committed"] is True and reply["runs"] == [C], reply
    assert _commit_files(repo, reply["sha"]) == {"pkg/c.py"}
    assert len(legs.calls) == 1


def test_a_leg_hitting_a_peer_import_grows_the_set_and_lands_after_green(chain, seeded, monkeypatch):
    monkeypatch.setattr(
        landing_closure, "_needs", lambda root, members, uncommitted: [],
    )
    legs = _legs(monkeypatch, [(joint.LEG_CO_TENANT, ("pkg/b.py",), "needs pkg/b.py"), (joint.LEG_CO_TENANT, ("pkg/c.py",), "x")])
    reply = _land(chain, A)
    assert reply["committed"] is True, reply
    assert reply["runs"] == [A, B, C]
    assert [call["members"] for call in legs.calls] == [[A], [A, B], [A, B, C]]
    assert _commit_files(chain, reply["sha"]) == {"pkg/a.py", "pkg/b.py", "pkg/c.py"}


def test_growth_stops_at_the_leg_budget_and_refuses_red_landing_nothing(chain, seeded, monkeypatch):
    monkeypatch.setattr(landing_closure, "_needs", lambda root, members, uncommitted: [])
    monkeypatch.setattr(closure_mode, "MAX_CLOSURE_LEGS", 2)
    legs = _legs(monkeypatch, [(joint.LEG_CO_TENANT, ("pkg/b.py",), "n"), (joint.LEG_CO_TENANT, ("pkg/c.py",), "n")])
    head = _git(chain, "rev-parse", "HEAD").strip()
    reply = _land(chain, A)
    assert reply["committed"] is False and reply["refused"] == closure_mode.REFUSED_RED
    assert len(legs.calls) == 2 and _git(chain, "rev-parse", "HEAD").strip() == head


def test_a_red_leg_with_no_peer_path_refuses_closure_red_naming_failing_ids(chain, seeded, monkeypatch):
    legs = _legs(monkeypatch, [("red", ("tests/test_x.py::test_one",), "boom")])
    head = _git(chain, "rev-parse", "HEAD").strip()
    reply = _land(chain, A)
    assert reply["committed"] is False and reply["refused"] == "closure_red"
    assert reply["failing"] == ["tests/test_x.py::test_one"] and "tests/test_x.py::test_one" in reply["error"]
    assert len(legs.calls) == 1, "a red with no peer path is never grown"
    assert _git(chain, "rev-parse", "HEAD").strip() == head
    assert _git(chain, "diff", "--cached", "--name-only").strip() == ""


def test_a_green_leg_lands_but_a_red_one_after_growth_does_not(chain, seeded, monkeypatch):
    monkeypatch.setattr(landing_closure, "_needs", lambda root, members, uncommitted: [])
    legs = _legs(monkeypatch, [(joint.LEG_CO_TENANT, ("pkg/b.py",), "n"), ("red", ("tests/test_x.py::t",), "boom")])
    reply = _land(chain, A)
    assert reply["refused"] == "closure_red" and reply["runs"] == [A, B]
    assert len(legs.calls) == 2


def test_an_unresolved_import_refuses_closure_unresolved_before_any_leg(chain, seeded, monkeypatch):
    legs = _legs(monkeypatch, [])
    monkeypatch.setattr(landing_closure, "_owner_state", lambda root, path, seed: ([], []))
    reply = _land(chain, A)
    assert reply["committed"] is False and reply["refused"] == "closure_unresolved"
    assert reply["unresolved"] and legs.calls == []


def test_a_failing_path_no_halted_run_owns_refuses_closure_unresolved_after_the_leg(chain, seeded, monkeypatch):
    monkeypatch.setattr(landing_closure, "_needs", lambda root, members, uncommitted: [])
    legs = _legs(monkeypatch, [(joint.LEG_CO_TENANT, ("pkg/ghost.py",), "needs ghost")])
    reply = _land(chain, A)
    assert reply["refused"] == "closure_unresolved" and len(legs.calls) == 1
    assert any("pkg/ghost.py" in row for row in reply["unresolved"])


def test_an_inconclusive_leg_refuses_and_lands_nothing(chain, seeded, monkeypatch):
    legs = _legs(monkeypatch, [("inconclusive", (), "export busy")])
    reply = _land(chain, A)
    assert reply["committed"] is False and reply["refused"] == closure_mode.REFUSED_INCONCLUSIVE
    assert len(legs.calls) == 1


def test_a_pre_existing_leg_lands_with_an_advisory(chain, seeded, monkeypatch):
    _legs(monkeypatch, [("pre_existing", ("tests/test_x.py::t",), "also fails at HEAD")])
    reply = _land(chain, A)
    assert reply["committed"] is True and reply["advisory"]


@pytest.mark.parametrize("raw", [None, "", "../x", ["a"], 7])
def test_a_malformed_closure_id_is_refused_typed(repo, raw):
    reply = closure_mode.land(repo, repo, {"closure_of": raw})
    assert reply["committed"] is False and reply["refused"] == closure_mode.REFUSED_ID


def test_a_run_without_an_own_delta_refuses_unresolved_never_an_empty_landing(repo, seeded, monkeypatch):
    legs = _legs(monkeypatch, [])
    reply = _land(repo, A)
    assert reply["committed"] is False and reply["refused"] == "closure_unresolved" and legs.calls == []


def test_closure_mode_is_routed_by_the_contract_and_joint_land_ids_needs_no_cycle(chain, seeded, monkeypatch):
    assert contract.mode_of({"closure_of": A}) == "closure"
    module = __import__(contract.MODE_MODULES["closure"], fromlist=["land"])
    assert module.land is closure_mode.land
    _legs(monkeypatch, [])
    assert joint.confirm_cycle(chain, [A, B]) is False
    reply = joint.land_ids(chain, chain, [A, B, C], leg=("green", "ok"))
    assert reply["committed"] is True and reply["joint"] == [A, B, C]
