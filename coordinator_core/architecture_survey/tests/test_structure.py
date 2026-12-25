"""structure.fetch: file-index from git, three needs from one structure-map answer, index from the currency door."""
from __future__ import annotations

import copy
import json
import urllib.error
from pathlib import Path

import pytest

from coordinator_core.architecture_survey import contract, structure
from coordinator_core.architecture_survey.structure import StructureUnavailable, fetch
from coordinator_core.git import git_state
from coordinator_core.git import run as git_run

REAL_COSTS = json.loads((Path(structure.__file__).parent / "rag_read_costs.json").read_text(encoding="utf-8"))
RUN_ID = "20261112T170000Z-ab12"
PAGES = ["docs/architecture/a.md", "docs/architecture/b.md"]
MAP = "project_structure_map"
INDEX = "example_retrieval_repo_show_index"
SHA = "a" * 40
HEAD = "b" * 40

ATLAS_ROWS = [
    {"path": "a/one.py", "system": "alpha"},
    {"path": "a/two.py", "system": "alpha"},
    {"path": "b/three.py", "system": "beta"},
]
TOUCH = {"sha": "c" * 40, "committed_at": "2026-12-01T00:00:00+00:00"}


def _map_envelope(name: str = "") -> dict:
    return {
        "verdict": "ok",
        "data": {
            "systems": [
                {"name": "alpha", "file_count": 2, "line_count": 30},
                {"name": "beta", "file_count": 1, "line_count": 5},
                {"name": "(tests)", "file_count": 9, "line_count": 90},
            ],
            "edges": [
                {"from_system": "alpha", "to_system": "beta", "weight": 3},
                {"from_system": "alpha", "to_system": "(tests)", "weight": 7},
            ],
            "files": [{"path": r["path"], "system": r["system"], "last_touch": TOUCH} for r in ATLAS_ROWS],
            "index_commit": HEAD,
            "last_touch_unavailable": None,
            "limits": {"excludes": "dynamic imports"},
            "boundary_citations": [{"source_file": "a/one.py"}],
        },
        "provenance": {"source_name": name},
    }


def _shortened_envelope() -> dict:
    env = _map_envelope()
    env["data"]["systems"] = [{"name": s["name"]} for s in env["data"]["systems"]]
    env["data"]["files"] = [{"path": r["path"]} for r in ATLAS_ROWS]
    env["provenance"]["shortened_tier"] = 1
    return env


def _index_envelope(*stamps: tuple[str, str]) -> dict:
    rows = [{"branch": b, "git_sha": s} for b, s in (stamps or (("work+dirty", SHA),))]
    return {"verdict": "ok", "data": {"refs": {"l2": {"branches": rows}}}, "provenance": {}}


PENDING = {"verdict": "partial_coverage", "data": {"pending": True, "retry_after_s": 15}, "provenance": {}}


def _costs(batched: bool = True, edges: bool = True, index: bool | None = None) -> dict:
    costs = copy.deepcopy(REAL_COSTS)
    costs["needs"]["edges"]["fetch"] = edges
    costs["index_currency"]["fetch"] = edges if index is None else index
    if batched:
        costs["needs"]["dead-paths"]["batched_door"] = "project_doc_links_batch"
        costs["doors"]["project_doc_links_batch"] = {"cost_class": "within", "timeout_ms": 700}
    return costs


class Clock:
    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakePost:
    """Answers each door from a queue of envelopes; the last one repeats."""

    def __init__(self, repo_root: Path, *, doc_envelope: dict | None = None, git_root: str | None = None,
                 source_name: str = "agent-klabauter", exc: Exception | None = None):
        self.calls: list[str] = []
        self.arguments: list[dict] = []
        self.timeouts: list[float] = []
        self.repo_root = repo_root
        self.git_root = git_root
        self.source_name = source_name
        self.exc = exc
        self.maps = [_map_envelope()]
        self.indexes = [_index_envelope()]
        self.doc_envelope = doc_envelope if doc_envelope is not None else {
            "data": {"results": [
                {"file": PAGES[0], "outbound": [
                    {"target": "gone.py", "link_kind": "path", "resolution": "target_missing"},
                    {"target": "ok.py", "link_kind": "path", "resolution": "resolved"},
                    {"target": "x", "link_kind": "path", "resolution": "unresolved"},
                    {"target": "y", "link_kind": "path", "resolution": "ambiguous"},
                ]},
                {"file": PAGES[1], "outbound": []},
            ]},
            "provenance": {"source_name": "agent-klabauter"},
        }

    def __call__(self, url, payload, timeout_s):
        door = payload["params"]["name"]
        self.calls.append(door)
        self.arguments.append(payload["params"]["arguments"])
        self.timeouts.append(timeout_s)
        assert url == "http://127.0.0.1:8767/mcp"
        if door == "project_list_sources":
            if self.exc:
                raise self.exc
            return {"data": {"resolution": {"git_root": self.git_root or str(self.repo_root)}},
                    "provenance": {"source_name": self.source_name}}
        if door in (MAP, INDEX):
            queue = self.maps if door == MAP else self.indexes
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, Exception):
                raise answer
            return copy.deepcopy(answer)
        assert door == "project_doc_links_batch"
        assert payload["params"]["arguments"] == {"paths": PAGES}
        assert timeout_s == pytest.approx(0.7)
        if self.exc:
            raise self.exc
        return self.doc_envelope


@pytest.fixture(autouse=True)
def _cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PROJECT_RAG_HTTP_HOST", raising=False)
    monkeypatch.delenv("PROJECT_RAG_HTTP_PORT", raising=False)


@pytest.fixture(autouse=True)
def git(monkeypatch):
    """`rev-list --count` answers from this dict; a None count is a sha git does not know."""
    state = {"behind": 0, "branch": "work", "argv": []}

    def _run(argv, **_kwargs):
        state["argv"].append(list(argv))
        known = state["behind"] is not None
        return git_run.GitResult(0 if known else 128, f"{state['behind']}\n" if known else "", "", False)

    monkeypatch.setattr(git_run, "run_git", _run)
    monkeypatch.setattr(git_state, "head_branch", lambda _root: state["branch"])
    return state


@pytest.fixture
def atlas(monkeypatch):
    monkeypatch.setattr(structure, "_file_index_need",
                        lambda _repo: structure._need(True, "git-ls-files", 0, None, ATLAS_ROWS))


def _run(tmp_path, post, costs=None, clock=None):
    run_dir = tmp_path / RUN_ID
    clock = clock or Clock()
    result = fetch(tmp_path, run_dir, PAGES, costs=costs or _costs(), post=post, sleep=clock.sleep, clock=clock)
    assert contract.validate_structure(result) == []
    return result, run_dir


def test_batched_door_yields_dead_paths_from_one_call(tmp_path, atlas):
    post = FakePost(tmp_path)
    result, run_dir = _run(tmp_path, post)
    assert json.loads((run_dir / "structure.json").read_text(encoding="utf-8")) == result
    need = result["needs"]["dead-paths"]
    assert need["covered"] and need["door"] == "project_doc_links_batch" and need["calls"] == 1
    assert [r["target"] for r in need["payload"]["dead"]] == ["gone.py", "x"]
    assert post.calls == ["project_list_sources", "project_doc_links_batch", MAP, INDEX]


def test_costs_without_batched_door_is_pending_and_calls_nothing(tmp_path, atlas):
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post, _costs(batched=False, edges=False))
    need = result["needs"]["dead-paths"]
    assert need["covered"] is False and need["reason"] == "batched-doc-links-door-pending"
    assert post.calls == []


def test_per_page_door_never_called_even_when_within(tmp_path):
    costs = _costs(batched=False, edges=False)
    assert costs["doors"]["project_doc_links"]["cost_class"] == "within"
    post = FakePost(tmp_path)
    _run(tmp_path, post, costs)
    assert post.calls == []


def test_batched_door_over_bar_is_pending(tmp_path):
    costs = _costs(edges=False)
    costs["doors"]["project_doc_links_batch"]["cost_class"] = "over-bar"
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post, costs)
    assert result["needs"]["dead-paths"]["reason"] == "batched-doc-links-door-pending"
    assert post.calls == []


def test_one_map_call_covers_three_needs_under_atlas_names(tmp_path, atlas):
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post, _costs(batched=False))
    assert post.calls == [MAP, INDEX]
    assert post.arguments[0] == {
        "project_root": str(tmp_path.resolve()),
        "mapping": {"alpha": ["a/one.py", "a/two.py"], "beta": ["b/three.py"]},
    }
    needs = result["needs"]
    for name in ("system-map", "edges", "last-touch"):
        assert needs[name]["covered"] and needs[name]["door"] == MAP
    assert (needs["edges"]["calls"], needs["system-map"]["calls"], needs["last-touch"]["calls"]) == (1, 0, 0)
    assert [(s["name"], s["file_count"], s["line_count"]) for s in result["systems"]] == [
        ("alpha", 2, 30), ("beta", 1, 5)]
    assert all(len(s["fingerprint"]) == 64 for s in result["systems"])
    assert needs["system-map"]["payload"]["uncounted"] == []
    assert needs["system-map"]["payload"]["limits"] == {"excludes": "dynamic imports"}
    edges = needs["edges"]["payload"]
    assert edges["edges"] == [{"from_system": "alpha", "to_system": "beta", "weight": 3}]
    assert edges["edges_left_out"] == 1 and "boundary_citations" not in edges
    last = needs["last-touch"]["payload"]
    assert last["head"] == HEAD and last["files"][0] == {"path": "a/one.py", **TOUCH}


def test_rows_that_say_file_path_read_the_same_as_the_older_names(tmp_path, atlas):
    """example-retrieval-repo renamed `path` and `file` to `file_path`, and default replies no longer name their source."""
    older, _ = _run(tmp_path, FakePost(tmp_path))
    post = FakePost(tmp_path)
    for row in post.maps[0]["data"]["files"]:
        row["file_path"] = row.pop("path")
    for page in post.doc_envelope["data"]["results"]:
        page["file_path"] = page.pop("file")
    for envelope in (post.maps[0], post.doc_envelope):
        del envelope["provenance"]
    renamed, _ = _run(tmp_path, post)
    assert renamed["needs"] == older["needs"]
    assert renamed["index"] == older["index"] and older["needs"]["last-touch"]["covered"]


def test_system_the_door_did_not_count_is_listed_and_gets_no_row(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps[0]["data"]["systems"] = post.maps[0]["data"]["systems"][:1]
    result, _ = _run(tmp_path, post)
    assert [s["name"] for s in result["systems"]] == ["alpha"]
    assert result["needs"]["system-map"]["payload"]["uncounted"] == ["beta"]


def test_stale_door_cache_mark_is_carried(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps[0]["data"]["door_cache"] = {"stale": True, "age_s": 12}
    result, _ = _run(tmp_path, post)
    assert result["needs"]["system-map"]["payload"]["door_cache"] == {"stale": True, "age_s": 12}


def test_pending_then_ok_waits_and_asks_again(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [PENDING, _map_envelope()]
    clock = Clock()
    result, _ = _run(tmp_path, post, _costs(batched=False), clock)
    assert post.calls == [MAP, INDEX, MAP]
    assert clock.slept == [15.0]
    assert result["needs"]["edges"]["covered"] and result["needs"]["edges"]["calls"] == 2
    assert post.timeouts[2] == pytest.approx(5.0)


def test_pending_past_the_bound_leaves_needs_uncovered(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [PENDING]
    clock = Clock()
    result, _ = _run(tmp_path, post, _costs(batched=False), clock)
    assert clock.slept == [15.0]
    for name in ("system-map", "edges", "last-touch"):
        need = result["needs"][name]
        assert not need["covered"] and need["reason"] == "door-pending: waited 15s"
    assert result["systems"] == []


def test_both_doors_are_asked_before_the_first_sleep_under_one_deadline(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [PENDING, _map_envelope()]
    post.indexes = [PENDING, _index_envelope()]
    clock = Clock()
    result, _ = _run(tmp_path, post, _costs(batched=False), clock)
    assert post.calls == [MAP, INDEX, MAP, INDEX]
    assert clock.slept == [15.0]
    assert result["index"]["state"] == "current"


@pytest.mark.parametrize("name", ["system-map", "last-touch"])
def test_shortened_reply_is_uncovered_as_shortened(tmp_path, atlas, name):
    post = FakePost(tmp_path)
    post.maps = [_shortened_envelope()]
    result, _ = _run(tmp_path, post)
    assert result["needs"][name]["reason"] == "door-reply-shortened"
    assert result["needs"]["edges"]["covered"] is True
    assert result["systems"] == []


def test_truncated_list_is_uncovered_as_truncated(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps[0]["data"]["truncation"] = {"lists": {"files": {"returned": 1, "total": 3}}}
    result, _ = _run(tmp_path, post)
    assert result["needs"]["last-touch"]["reason"] == "door-reply-truncated"
    assert result["needs"]["system-map"]["covered"] is True
    assert result["index"]["unindexed"] is None


def test_unavailable_last_touch_gives_the_door_reason(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps[0]["data"]["last_touch_unavailable"] = "git_log_failed"
    result, _ = _run(tmp_path, post)
    assert result["needs"]["last-touch"]["reason"] == "git_log_failed"


def test_unreadable_atlas_makes_no_map_call(tmp_path):
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post, _costs(batched=False))
    assert post.calls == [INDEX]
    reason = result["needs"]["file-index"]["reason"]
    for name in ("system-map", "edges", "last-touch"):
        assert result["needs"][name]["reason"] == reason and result["needs"][name]["calls"] == 0


def test_stamp_at_head_is_current_and_index_commit_is_never_used(tmp_path, atlas, git):
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post)
    index = result["index"]
    assert (index["commit"], index["commits_behind"], index["state"]) == (SHA, 0, "current")
    assert index["commit"] != HEAD
    assert index["dropped_paths"] is None and index["unindexed"] == []
    assert "dropped_paths" in index["reason"]
    assert git["argv"] == [["-C", str(tmp_path.resolve()), "rev-list", "--count", f"{SHA}..HEAD"]]


def test_missing_fields_on_an_unshortened_reply_are_named_as_missing(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [_shortened_envelope()]
    del post.maps[0]["provenance"]["shortened_tier"]
    result, _ = _run(tmp_path, post)
    for name in ("system-map", "last-touch"):
        assert result["needs"][name]["reason"] == "door-reply-missing-fields"


def test_stamp_behind_head(tmp_path, atlas, git):
    git["behind"] = 4
    result, _ = _run(tmp_path, FakePost(tmp_path))
    assert (result["index"]["commits_behind"], result["index"]["state"]) == (4, "behind")


def test_first_row_for_the_branch_is_taken_and_a_stale_reply_is_noted(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.indexes = [_index_envelope(("main", "d" * 40), ("work", SHA), ("work+dirty", "e" * 40))]
    post.indexes[0]["data"]["door_cache"] = {"stale": True, "age_s": 40}
    result, _ = _run(tmp_path, post)
    assert result["index"]["commit"] == SHA
    assert "of 2 for branch work" in result["index"]["reason"]
    assert "age 40s" in result["index"]["reason"]


@pytest.mark.parametrize("answer, behind, expected", [
    (_index_envelope(("other", SHA)), 0, "no index stamp for branch work"),
    (_index_envelope(), None, "unknown to git"),
    ({"verdict": "timeout", "data": {}}, 0, "door-degraded"),
    (StructureUnavailable("down"), 0, "door-failed: StructureUnavailable"),
    (RuntimeError("boom"), 0, "door-failed: RuntimeError"),
    (PENDING, 0, "door-pending"),
    ({"verdict": "ok", "data": {}, "provenance": {"source_name": "other"}}, 0, "another project"),
])
def test_index_without_a_usable_stamp_is_unmeasured_and_never_raises(tmp_path, atlas, git, answer, behind, expected):
    git["behind"] = behind
    post = FakePost(tmp_path)
    post.indexes = [answer]
    result, _ = _run(tmp_path, post)
    index = result["index"]
    assert (index["commit"], index["commits_behind"], index["state"]) == (None, None, "unmeasured")
    assert expected in index["reason"]
    assert result["needs"]["edges"]["covered"] is True


def test_index_not_fetched_is_unmeasured(tmp_path, atlas):
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post, _costs(batched=False, index=False))
    assert post.calls == [MAP]
    assert result["index"]["state"] == "unmeasured" and "not fetched" in result["index"]["reason"]


def test_edges_without_the_fetch_opt_in_stay_door_over_bar_and_uncalled(tmp_path, atlas):
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post, _costs(edges=False))
    for name in ("system-map", "edges", "last-touch"):
        need = result["needs"][name]
        assert need["covered"] is False and need["calls"] == 0 and need["payload"] is None
        assert need["reason"].startswith("door-over-bar")
    assert MAP not in post.calls


def test_edges_opt_in_refused_when_caller_cost_over_the_bar(tmp_path, atlas):
    costs = _costs()
    costs["doors"][MAP]["caller_process_ms_median"] = 900
    post = FakePost(tmp_path)
    result, _ = _run(tmp_path, post, costs)
    assert result["needs"]["edges"]["covered"] is False
    assert MAP not in post.calls


def test_degraded_map_is_uncovered_not_a_raise(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [{"verdict": "warming", "data": {}, "provenance": {"source_name": "agent-klabauter"}}]
    result, _ = _run(tmp_path, post)
    for name in ("system-map", "edges", "last-touch"):
        assert result["needs"][name]["reason"] == "door-degraded"


def test_map_timeout_is_door_failed(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [TimeoutError("slow")]
    result, _ = _run(tmp_path, post)
    assert result["needs"]["edges"]["reason"] == "door-failed: TimeoutError"


def test_unreachable_map_door_raises_without_asking_the_index(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [StructureUnavailable("rag daemon unreachable")]
    with pytest.raises(StructureUnavailable, match="unreachable"):
        _run(tmp_path, post, _costs(batched=False))
    assert post.calls == [MAP]


def test_map_envelope_naming_another_project_raises(tmp_path, atlas):
    post = FakePost(tmp_path)
    post.maps = [_map_envelope("other")]
    with pytest.raises(StructureUnavailable, match="another project"):
        _run(tmp_path, post, _costs(batched=False))


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_file_index_uncovered_when_the_recorded_atlas_is_unreadable(tmp_path):
    result = fetch(tmp_path, tmp_path / RUN_ID, PAGES, costs=_costs(batched=False, edges=False))
    need = result["needs"]["file-index"]
    assert need["covered"] is False and need["payload"] is None and need["reason"]


def test_recorded_costs_point_the_three_needs_at_the_structure_map():
    for name in ("system-map", "edges", "last-touch"):
        assert REAL_COSTS["needs"][name]["door"] == MAP
    assert REAL_COSTS["doors"][MAP]["pending"] == {"max_wait_s": 20}
    assert REAL_COSTS["system_set"]["accepts_caller_mapping"] is True
    assert structure._edges_door(REAL_COSTS) == MAP


def test_foreign_project_identity_raises_and_calls_only_identity(tmp_path):
    post = FakePost(tmp_path, git_root=str(tmp_path / "other"))
    with pytest.raises(StructureUnavailable, match="another project"):
        _run(tmp_path, post)
    assert post.calls == ["project_list_sources"]


@pytest.mark.parametrize("exc", [TimeoutError("t"), OSError("o"), ValueError("v"), KeyError("k")])
def test_identity_probe_failure_raises_structure_unavailable(tmp_path, exc):
    with pytest.raises(StructureUnavailable, match="identity probe failed"):
        _run(tmp_path, FakePost(tmp_path, exc=exc))


def test_envelope_naming_another_project_raises(tmp_path):
    env = {"data": {"results": []}, "provenance": {"source_name": "other"}}
    with pytest.raises(StructureUnavailable, match="another project"):
        _run(tmp_path, FakePost(tmp_path, doc_envelope=env))


def test_cwd_outside_repo_root_raises_and_calls_nothing(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    post = FakePost(repo)
    with pytest.raises(StructureUnavailable, match="working directory"):
        fetch(repo, tmp_path / RUN_ID, PAGES, costs=_costs(), post=post)
    assert post.calls == []


def test_cwd_under_repo_root_is_accepted(tmp_path, monkeypatch):
    sub = tmp_path / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    result, _ = _run(tmp_path, FakePost(tmp_path))
    assert result["needs"]["dead-paths"]["covered"]


def test_unreachable_daemon_propagates(tmp_path):
    post = FakePost(tmp_path, exc=StructureUnavailable("rag daemon unreachable"))
    with pytest.raises(StructureUnavailable, match="unreachable"):
        _run(tmp_path, post)


def test_timeout_on_dead_paths_is_covered_false_not_a_raise(tmp_path):
    class TimeoutOnDoor(FakePost):
        def __call__(self, url, payload, timeout_s):
            if payload["params"]["name"] == "project_doc_links_batch":
                self.calls.append("project_doc_links_batch")
                raise TimeoutError("slow")
            return super().__call__(url, payload, timeout_s)

    post = TimeoutOnDoor(tmp_path)
    result, _ = _run(tmp_path, post)
    need = result["needs"]["dead-paths"]
    assert need["covered"] is False and need["reason"] == "door-failed: TimeoutError"
    assert post.calls.count("project_doc_links_batch") == 1


def test_degraded_envelope_is_covered_false(tmp_path):
    env = {"verdict": "source_unspecified", "data": {}, "provenance": {"source_name": "agent-klabauter"}}
    result, _ = _run(tmp_path, FakePost(tmp_path, doc_envelope=env))
    assert result["needs"]["dead-paths"] == {
        "covered": False, "door": "project_doc_links_batch", "calls": 1, "reason": "door-degraded", "payload": None}


def test_address_expands_env_defaults(monkeypatch):
    assert structure._address(REAL_COSTS) == "http://127.0.0.1:8767/mcp"
    monkeypatch.setenv("PROJECT_RAG_HTTP_PORT", "9000")
    assert structure._address(REAL_COSTS) == "http://127.0.0.1:9000/mcp"


def test_default_post_refused_connection_is_unavailable(monkeypatch):
    # A real closed port is not refused promptly on Windows (SYN retries run ~2s, past the
    # timeout, surfacing TimeoutError); inject the refusal so the mapping is tested, not the OS.
    def _refuse(*_a, **_k):
        raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

    monkeypatch.setattr(structure.urllib.request, "urlopen", _refuse)
    with pytest.raises(StructureUnavailable, match="unreachable"):
        structure._default_post("http://127.0.0.1:1/mcp", {"jsonrpc": "2.0"}, 1.0)
