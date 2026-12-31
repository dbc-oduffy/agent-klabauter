"""box.scratch_inputs: what is listed, what is withheld or skipped, paging, budget and read-only behaviour."""
import hashlib
import importlib.util
import json
import os
import struct
import time
from pathlib import Path

import pytest

from coordinator_core import scratch_inputs
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.git import git_state
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import box_root_inventory as bri
from coordinator_core.ops import box_scratch_inputs as mod

REPO_ROOT = Path(__file__).resolve().parents[3]
WORD = "secretco"
TOKEN = "sk-" + "ant-" + "a1" * 12
CLONE = "tools/likeness-prototype/clone_inputs.json"


def _index(repo: Path, names, stage: int = 0) -> None:
    """A version 2 git index holding ``names``; a nonzero ``stage`` makes it unmerged."""
    body = b"DIRC" + struct.pack(">II", 2, len(names))
    for name in sorted(n.encode("utf-8") for n in names):
        entry = struct.pack(">10I", 0, 0, 0, 0, 0, 0, 0o100644, 0, 0, 0) + bytes(20)
        entry += struct.pack(">H", (stage << 12) | len(name)) + name
        body += entry + bytes(8 - len(entry) % 8)
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "index").write_bytes(body + hashlib.sha1(body).digest())


def _repo(path: Path, files: dict) -> Path:
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    path.mkdir(parents=True, exist_ok=True)
    _index(path, list(files))
    return path


@pytest.fixture
def box(tmp_path, monkeypatch):
    registry: dict = {"distill.refused_words": []}
    extra: dict = {}
    scratch = tmp_path / "sroot"
    scratch.mkdir()
    monkeypatch.setattr(mod, "_LISTED", None)
    monkeypatch.setattr(mod, "configured_scratch_root", lambda: str(scratch))
    monkeypatch.setattr(bri, "_registry", lambda: dict(registry))
    monkeypatch.setattr(
        bri, "_settings", lambda: ({**registry, "paths.scratch_root": str(scratch), **extra}, [])
    )
    monkeypatch.setattr(bri, "_home", lambda: tmp_path / "home")

    class Box:
        tmp = tmp_path

        @staticmethod
        def add(name, files):
            path = _repo(tmp_path / name, files)
            registry[f"repos.{name}"] = str(path)
            return path

    Box.registry, Box.settings, Box.scratch = registry, extra, scratch
    return Box


def _chain(**params):
    replies = [mod.scratch_inputs_op(dict(params))]
    while not replies[-1]["complete"]:
        assert len(replies) < 5000
        replies.append(mod.scratch_inputs_op({**params, "cursor": replies[-1]["cursor"]}))
    return replies


def _rows(replies):
    return [(r["repo"]["key"], row["file"], row["line"], row["key"], row["path"]) for r in replies for row in r["rows"]]


def _by_file(reply):
    return {row["file"]: row for row in reply["rows"]}


def test_default_call_lists_code_and_data_rows_and_settings(box):
    repo = box.add("a", {
        "pkg/load.py": "import os\nopen('scratch/models/m.bin')\n",
        CLONE: json.dumps({"inputs": {
            "acc": {"env": "LIKENESS_ACC", "rel": "scratch/acc-breach"},
            "kept": {"rel": "state/likeness/kept"},
        }}),
        "pkg/state.py": "open('state/scratch/d.bin')\n",
        "pkg/computed.py": "def f(n):\n    open(f'scratch/m/{n}.bin')\n",
    })
    (repo / "scratch" / "models").mkdir(parents=True)
    (repo / "scratch" / "models" / "m.bin").write_bytes(b"x")
    box.settings["stores.demo.path"] = str(box.scratch / "demo")

    reply = mod.scratch_inputs_op({})

    assert reply["complete"] is True and reply["cursor"] is None
    assert reply["repo"] == {"key": "repos.a", "path": str(repo), "state": "ok"}
    rows = _by_file(reply)
    assert rows["pkg/load.py"] == {
        "file": "pkg/load.py", "line": 2, "key": None, "path": "scratch/models/m.bin",
        "withheld": False, "target_exists": True,
    }
    assert rows[CLONE]["key"] == "inputs.acc.rel" and rows[CLONE]["line"] is None
    assert rows[CLONE]["target_exists"] is False
    assert rows["pkg/state.py"]["path"] == "state/scratch/d.bin"
    assert rows["pkg/computed.py"]["target_exists"] is None
    assert len(reply["rows"]) == 4
    assert reply["settings"] == [{
        "key": "stores.demo.path", "path": str(box.scratch / "demo"), "withheld": False, "target_exists": False,
    }]
    assert reply["refusal_lists"] == "ok" and reply["note"] == mod.NOTE and reply["process_ms"] <= 500


def test_records_are_counted_and_not_listed(box):
    read = "open('scratch/m.bin')\n"
    listed = {"tasks/run.py": read, "pkg/tests/inputs.json": json.dumps({"model": "scratch/approved"})}
    records = {
        "state/run.py": read, "docs/run.py": read, "archive/run.py": read, "a/scratch/run.py": read,
        ".coordinator-local/run.py": read, "a/fixtures/inputs.json": json.dumps({"model": "scratch/m"}),
    }
    box.add("a", {**listed, **records})

    reply = mod.scratch_inputs_op({})

    assert set(_by_file(reply)) == set(listed)
    assert reply["skipped"]["run_records"] == len(records)


def test_refused_repo_is_neither_opened_nor_named(box, monkeypatch):
    box.add("a", {"pkg/a.py": "open('scratch/m.bin')\n", f"pkg/{WORD}.py": "open('scratch/n.bin')\n"})
    box.add(f"hidden-{WORD}", {"pkg/b.py": "open('scratch/m.bin')\n"})
    box.registry["distill.refused_words"] = [WORD]
    box.settings[f"stores.{WORD}.path"] = str(box.scratch / "x")
    opened = []
    real = bri._read_plain
    monkeypatch.setattr(bri, "_read_plain", lambda path, limit: opened.append(path) or real(path, limit))

    replies = _chain()

    assert replies[0]["repos_refused"] == 1
    assert [r["repo"]["key"] for r in replies] == ["repos.a"]
    assert replies[0]["settings"] == []
    assert opened and not any(WORD in path for path in opened)
    assert WORD not in json.dumps(replies)


def test_unset_refusal_lists_open_nothing(box, monkeypatch):
    box.add("a", {"pkg/a.py": "open('scratch/m.bin')\n"})
    del box.registry["distill.refused_words"]
    box.settings["stores.demo.path"] = str(box.scratch / "demo")
    monkeypatch.setattr(bri, "_read_plain", lambda *a: pytest.fail("opened a file"))

    reply = mod.scratch_inputs_op({})

    assert reply["repo"] is None and reply["cursor"] is None and reply["complete"] is True
    assert reply["rows"] == [] and reply["refusal_lists"] == "missing"
    assert reply["settings"] == [
        {"key": "stores.demo.path", "path": None, "withheld": True, "target_exists": None}
    ]
    assert all(key in reply["note"] for key in bri._CLOSED_KEYS)


def test_credential_shaped_path_is_never_printed(box):
    box.add("a", {"pkg/a.py": f"open('scratch/{TOKEN}/m.bin')\n"})
    box.settings["stores.demo.path"] = str(box.scratch / TOKEN)

    reply = mod.scratch_inputs_op({})

    assert TOKEN not in json.dumps(reply)
    (row,) = reply["rows"]
    assert row["file"] == "pkg/a.py" and row["line"] == 1
    assert row["path"] is None and row["withheld"] is True and row["target_exists"] is None
    assert reply["settings"][0]["path"] is None and reply["settings"][0]["withheld"] is True


def test_settings_rows_values_arrays_and_what_is_absent(box):
    repo = box.add("a", {})
    box.settings.update({
        "demo.models": [str(box.scratch / "one"), str(box.tmp / "durable" / "two"), "scratch/three"],
        "demo.state": str(repo / "state" / "scratch" / "s"),
        "paths.build_root": str(box.scratch / "b"),
        "demo.model": str(box.tmp / "sroot-other" / "m"),
    })

    reply = mod.scratch_inputs_op({})

    assert [(r["key"], r["path"]) for r in reply["settings"]] == [
        ("demo.models", str(box.scratch / "one")),
        ("demo.models", "scratch/three"),
        ("demo.state", str(repo / "state" / "scratch" / "s")),
    ]
    assert reply["settings"][1]["target_exists"] is None


def test_a_variable_target_is_looked_for_in_the_named_repo(box):
    other = box.add("other", {})
    (other / "scratch" / "x").mkdir(parents=True)
    box.add("a", {"cfg/inputs.json": json.dumps({
        "model": "${repos.other}/scratch/x",
        "data": "${paths.scratch_root}/gone",
        "env": "$UNKNOWN/scratch/y",
    })})

    reply = mod.scratch_inputs_op({})

    assert [(r["path"], r["target_exists"]) for r in reply["rows"]] == [
        ("${repos.other}/scratch/x", True),
        ("${paths.scratch_root}/gone", False),
        ("$UNKNOWN/scratch/y", None),
    ]


@pytest.mark.skipif(os.name == "nt", reason="a drive letter is a real path here")
def test_a_drive_letter_target_is_not_looked_for_on_posix(box, monkeypatch):
    monkeypatch.setattr(mod, "configured_scratch_root", lambda: "Q:\\Sroot")
    box.add("a", {"cfg/inputs.json": json.dumps({"model": "q:\\sroot\\m.bin"})})

    (row,) = mod.scratch_inputs_op({})["rows"]

    assert row["path"].lower() == "q:/sroot/m.bin" and row["target_exists"] is None


def test_two_keys_for_one_repo_are_visited_once_and_a_plain_folder_is_named(box):
    repo = box.add("a", {"pkg/a.py": "open('scratch/m.bin')\n"})
    box.registry["repos.b"] = str(repo)
    (box.tmp / "plain").mkdir()
    box.registry["repos.plain"] = str(box.tmp / "plain")
    box.registry["repos.zzz"] = str(box.tmp / "gone")

    replies = _chain()

    assert [(r["repo"]["key"], r["repo"]["state"]) for r in replies] == [
        ("repos.a", "ok"), ("repos.plain", "not_a_repo"), ("repos.zzz", "missing"),
    ]
    assert [r["settings"] is None for r in replies] == [False, True, True]


def test_an_unmerged_index_is_unreadable_and_the_next_repo_is_still_visited(box):
    broken = box.add("a", {"pkg/a.py": "open('scratch/m.bin')\n"})
    _index(broken, ["pkg/a.py"], stage=1)
    box.add("b", {"pkg/b.py": "open('scratch/m.bin')\n"})

    replies = _chain()

    assert [r["repo"]["state"] for r in replies] == ["unreadable", "ok"]
    assert [row[1] for row in _rows(replies)] == ["pkg/b.py"]


def test_small_budgets_give_the_same_rows_each_once(box):
    for name in ("a", "b"):
        box.add(name, {f"pkg/f{i:02}.py": f"open('scratch/m{i}.bin')\n" for i in range(40)})
    whole = _chain(budget_ms=mod.MAX_BUDGET_MS)

    paged = _chain(budget_ms=1)

    assert len(paged) > 2
    assert _rows(paged) == _rows(whole)
    assert len(_rows(paged)) == len(set(_rows(paged))) == 80


def test_a_changed_repo_list_or_a_bad_cursor_is_refused(box):
    box.add("a", {"pkg/a.py": "x = 1\n"})
    box.add("b", {"pkg/b.py": "x = 1\n"})
    cursor = mod.scratch_inputs_op({})["cursor"]
    assert cursor

    for bad in ("nonsense", "W10=", cursor[:-6]):
        with pytest.raises(CallerFacingValidationError, match="start again without a cursor"):
            mod.scratch_inputs_op({"cursor": bad})
    box.add("c", {})
    with pytest.raises(CallerFacingValidationError, match="start again without a cursor"):
        mod.scratch_inputs_op({"cursor": cursor})


@pytest.mark.parametrize("params", [{"extra": 1}, {"budget_ms": 0}, {"budget_ms": 201}, {"budget_ms": True}, {"cursor": 3}])
def test_bad_params_are_refused(box, params):
    with pytest.raises(CallerFacingValidationError):
        mod.scratch_inputs_op(params)


def _tree(root: Path):
    return sorted(
        (str(p.relative_to(root)), p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
        for p in root.rglob("*")
    )


def test_nothing_is_written(box):
    box.add("a", {"pkg/a.py": "open('scratch/m.bin')\n", "cfg/inputs.json": "{not json scratch"})
    before = _tree(box.tmp)

    reply = mod.scratch_inputs_op({})

    assert reply["skipped"]["unparsed"] == 1
    assert _tree(box.tmp) == before
    assert OP_CLASSIFICATION["box.scratch_inputs"] is OpClass.COMPUTE_ONLY


def test_size_limits_name_each_file_too_large(box):
    head = b"open('scratch/m.bin')\n#"
    at_cap = head + b"x" * (mod.PARSE_MAX - len(head))
    last_line = b"#" + b"x" * mod.PARSE_MAX + b"\nopen('scratch/n.bin')\n"
    box.add("a", {
        "pkg/at.py": at_cap,
        "pkg/over.py": at_cap + b"x",
        "pkg/last.py": last_line,
        "pkg/silent.py": b"#" + b"x" * mod.PARSE_MAX,
        "pkg/huge.py": b"#" + b"x" * mod.READ_MAX,
    })

    reply = mod.scratch_inputs_op({"budget_ms": mod.MAX_BUDGET_MS})

    assert reply["complete"] is True
    assert set(_by_file(reply)) == {"pkg/at.py"}
    assert reply["too_large_files"] == ["pkg/huge.py", "pkg/last.py", "pkg/over.py"]
    assert reply["skipped"]["too_large"] == 3


def test_each_call_stays_within_its_process_time(box):
    body = "open('scratch/m.bin')\n" + "x = 1\n" * 50
    box.add("a", {f"pkg/d{i % 20}/f{i:04}.py": body for i in range(2000)})

    replies = _chain()

    assert max(r["process_ms"] for r in replies) <= 500
    assert len(_rows(replies)) == 2000


def test_a_slow_listing_does_not_eat_the_scan_and_is_not_repeated(box, monkeypatch):
    repo = box.add("a", {f"pkg/f{i:04}.py": "open('scratch/m.bin')\n" for i in range(1500)})
    real = git_state.read_index_paths
    listed = []

    def slow(path):
        listed.append(path)
        end = time.thread_time() + 0.2
        while time.thread_time() < end:
            pass
        return real(path)

    monkeypatch.setattr(git_state, "read_index_paths", slow)

    first = mod.scratch_inputs_op({"budget_ms": 100})
    second = mod.scratch_inputs_op({"budget_ms": 100, "cursor": first["cursor"]})

    assert len(first["rows"]) > 3 and len(second["rows"]) > 3
    assert len(listed) == 1
    _index(repo, [f"pkg/f{i:04}.py" for i in range(1499)])
    mod.scratch_inputs_op({"budget_ms": 1})
    assert len(listed) == 2


def test_data_key_rule_agrees_with_machine_local():
    spec = importlib.util.spec_from_file_location(
        "_machine_local_for_scratch", REPO_ROOT / "coordinator" / "templates" / "bin" / "_machine_local.py"
    )
    machine_local = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(machine_local)
    keys = [
        "stores.demo.path", "stores.scratch.path", "stores.demo.url", "paths.data_root", "paths.durable_root",
        "paths.scratch_root", "paths.build_root", "paths.cache_root", "repos.x", "engine.working_repos.x",
        "external_workspaces.x.path", "plugin.mirrors.x", "publish.out", "repo_bundle.x", "demo.provenance.model",
        "demo.model", "demo.staging_dir", "demo.run_output", "demo.outputs", "demo.log", "demo.catalog",
    ]

    ours = {key: scratch_inputs.is_data_key(key) for key in keys}

    assert ours == {key: machine_local._is_data_key(key) for key in keys}
    assert ours["stores.scratch.path"] is True and ours["paths.scratch_root"] is False
