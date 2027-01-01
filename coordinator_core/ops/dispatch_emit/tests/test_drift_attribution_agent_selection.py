"""`session_agent_ids(paths=...)` asks only the agents a complete claim index names for those paths."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import drift_attribution as da
from coordinator_core.session import claim_index, core, touch_record

SID = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-0000-0000-0000-000000000000"
MINE, THEIRS, IDLE = "agent-mine", "agent-theirs", "agent-idle"
PATH = "p.py"

_OPENED: list | None = None


def _audit(event: str, args: tuple) -> None:
    if _OPENED is not None and event == "open" and args and isinstance(args[0], str):
        _OPENED.append(args[0])


sys.addaudithook(_audit)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / PATH).write_text("mine\n")
    return tmp_path


def _hub(repo: Path) -> Path:
    return Path(core.sessions_dir(str(repo)))


def _dispatch(repo: Path, *agents: str) -> None:
    ledger = _hub(repo) / SID / "dispatched-agents.txt"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as fh:
        fh.writelines(f"{a}\texecutor\n" for a in agents)


def _agent(repo: Path, agent_id: str, owner: str = SID) -> Path:
    home = _hub(repo) / ".agents" / agent_id
    home.mkdir(parents=True, exist_ok=True)
    (home / "em-session-id.txt").write_text(owner + "\n", encoding="utf-8")
    return home


def _write(repo: Path, agent_id: str, rel: str = PATH) -> None:
    touch_record.append_event(
        touch_record.sink_path(_hub(repo) / ".agents" / agent_id), session_id=SID, agent_id=agent_id,
        verb=touch_record.VERB_TOUCH, path=rel, content_hash=touch_record.compute_content_hash(repo / rel),
    )


def _build_index(repo: Path) -> Path:
    index_dir = Path(touch_record.claim_index_dir(str(_hub(repo))))
    claim_index._run_build(claim_index._BuildFlight(), str(_hub(repo)), str(index_dir))
    assert (index_dir / touch_record.CLAIM_INDEX_COMPLETE).is_file()
    return index_dir


def _run_owned(repo: Path) -> list:
    agents = da.session_agent_ids(repo, SID, [PATH])
    return da.classify(repo, repo, [PATH], [PATH], session_id=SID, agent_ids=agents, run_started_at=0.0)["run_owned"]


def _scene(repo: Path) -> None:
    _dispatch(repo, MINE, THEIRS, IDLE)
    for agent, owner in ((MINE, SID), (THEIRS, OTHER), (IDLE, SID)):
        _agent(repo, agent, owner)
    _write(repo, MINE)
    _write(repo, THEIRS)


def test_a_writing_session_agent_is_selected_and_a_foreign_or_idle_one_is_not(repo) -> None:
    _scene(repo)
    _build_index(repo)
    assert da.session_agent_ids(repo, SID, [PATH]) == [MINE]
    assert _run_owned(repo) == [PATH]


def test_a_released_write_still_selects_its_agent(repo) -> None:
    _scene(repo)
    touch_record.append_event(
        touch_record.sink_path(_hub(repo) / ".agents" / MINE), session_id=SID, agent_id=MINE,
        verb=touch_record.VERB_RELEASE, path=PATH,
    )
    _build_index(repo)
    assert da.session_agent_ids(repo, SID, [PATH]) == [MINE]


def test_a_write_after_the_build_is_indexed(repo) -> None:
    _scene(repo)
    _build_index(repo)
    _write(repo, IDLE)
    assert da.session_agent_ids(repo, SID, [PATH]) == [MINE, IDLE]


@pytest.mark.parametrize("damage", ["absent", "unstamped", "unreadable", "rebuilt"])
def test_an_unusable_index_reads_every_owned_agent(repo, monkeypatch, damage) -> None:
    _scene(repo)
    if damage != "absent":
        index_dir = _build_index(repo)
    if damage == "unstamped":
        (index_dir / touch_record.CLAIM_INDEX_COMPLETE).unlink()
    elif damage == "unreadable":
        def _refuse(_path):
            raise PermissionError("unreadable")
        monkeypatch.setattr(claim_index, "_read_index_names", _refuse)
    elif damage == "rebuilt":
        real = claim_index._read_index_names

        def _swap(path):
            (index_dir / claim_index._BUILD_TOKEN_FILE).write_text("another-build", encoding="utf-8")
            return real(path)
        monkeypatch.setattr(claim_index, "_read_index_names", _swap)
    assert da.session_agent_ids(repo, SID, [PATH]) == [MINE, IDLE]
    assert _run_owned(repo) == [PATH]


def test_reads_do_not_grow_with_agents_that_wrote_no_landing_path(repo) -> None:
    global _OPENED
    _scene(repo)
    _build_index(repo)

    def _count() -> int:
        global _OPENED
        touch_record._AGENT_OWNER_CACHE.clear()
        claim_index._INDEX_NAMES_CACHE.clear()
        _OPENED = []
        try:
            assert da.session_agent_ids(repo, SID, [PATH]) == [MINE]
            return len(_OPENED)
        finally:
            _OPENED = None

    base = _count()
    added = [f"agent-added-{n}" for n in range(2000)]
    _dispatch(repo, *added)
    for agent in added:
        _agent(repo, agent)
    assert _count() == base
