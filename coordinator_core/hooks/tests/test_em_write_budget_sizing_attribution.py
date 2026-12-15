"""`_em_write_budget.unfired_sizings` attributes a sizing only when this session's touch record holds a
timestamped claim for it and it is still current; `hand_write_deny` names the judged write target.
The repo is a bare tmp `.git` dir; the touch record is written through `touch_record.append_event`."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.lifecycle import git_common_dir
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for

SID = "sess-sizing-attribution"
TODAY = "2026-12-08"
STALE = "state/sizings/2026-12-06-scorecard-05.yaml"
OWN = f"state/sizings/2026-12/{TODAY}-own-aaaaaa.yaml"


def _epoch(day: str, hour: int = 12) -> float:
    y, m, d = (int(p) for p in day.split("-"))
    return dt.datetime(y, m, d, hour, tzinfo=dt.timezone.utc).timestamp()


def _touch(root: Path, rel: str, verb: str = touch_record.VERB_TOUCH, day: str = TODAY, hour: int = 12) -> None:
    sink = session_dir_for(git_common_dir(root), SID) / touch_record.RECORD_FILENAME
    touch_record.append_event(
        sink, session_id=SID, agent_id=None, verb=verb, path=rel, timestamp=_epoch(day, hour), name=None
    )


def _sizing(root: Path, rel: str, status: str | None = None) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text("route: s\n" + (f"status: {status}\n" if status else ""))


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.setattr(hook, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: False)
    return repo


def _payload(root: Path) -> dict:
    return {"session_id": SID, "cwd": str(root)}


def _deny_text(root: Path, rel: str = "src/mod.py") -> str:
    return str(hook.hand_write_deny(_payload(root), SID, str(root / rel)))


def test_a_foreign_stale_sizing_in_the_record_is_never_attributed_or_cited(root: Path) -> None:
    _sizing(root, STALE)
    _touch(root, "docs/notes.md")
    _touch(root, STALE)
    assert hook.unfired_sizings(_payload(root), SID) == ([], [])
    text = _deny_text(root)
    assert "scorecard-05" not in text and "has not fired" in text


def test_this_sessions_own_current_unfired_sizing_is_attributed_and_cited(root: Path) -> None:
    _sizing(root, OWN, "routed")
    _touch(root, STALE)
    _touch(root, OWN)
    assert hook.unfired_sizings(_payload(root), SID) == ([OWN], [OWN])
    text = _deny_text(root)
    assert OWN in text and "scorecard-05" not in text


def test_a_sizing_dated_the_session_day_but_after_a_midnight_start_is_current(root: Path) -> None:
    later = "state/sizings/2026-12/2026-12-09-next-bbbbbb.yaml"
    _sizing(root, later)
    _touch(root, "docs/notes.md")
    _touch(root, later, day="2026-12-09", hour=1)
    assert hook.unfired_sizings(_payload(root), SID) == ([later], [later])


@pytest.mark.parametrize("status", ["shipped", "declined", "superseded", "Shipped"])
def test_a_terminal_status_sizing_is_not_attributed(root: Path, status: str) -> None:
    _sizing(root, OWN, status)
    _touch(root, OWN)
    assert hook.unfired_sizings(_payload(root), SID) == ([], [])


@pytest.mark.parametrize("status", [None, "draft", "sized", "routed"])
def test_a_live_status_sizing_is_attributed(root: Path, status: str | None) -> None:
    _sizing(root, OWN, status)
    _touch(root, OWN)
    assert hook.unfired_sizings(_payload(root), SID) == ([OWN], [OWN])


def test_a_released_sizing_is_not_attributed(root: Path) -> None:
    _sizing(root, OWN)
    _touch(root, OWN)
    _touch(root, OWN, verb=touch_record.VERB_RELEASE, hour=13)
    assert hook.unfired_sizings(_payload(root), SID) == ([], [])


def test_a_sizing_whose_run_minted_is_attributed_but_not_unfired(root: Path) -> None:
    _sizing(root, OWN)
    _touch(root, OWN)
    run = root / "state" / "warp" / "ask-20261208T000000-abcdef"
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"sizing_rel": OWN}))
    assert hook.unfired_sizings(_payload(root), SID) == ([OWN], [])
    assert "has not fired" not in _deny_text(root)


def test_an_empty_or_unreadable_record_attributes_nothing(root: Path) -> None:
    _sizing(root, OWN)
    assert hook.unfired_sizings(_payload(root), SID) == ([], [])
    assert hook.unfired_sizings({"session_id": SID, "cwd": str(root.parent / "no-repo")}, SID) == ([], [])


def test_a_degraded_touch_record_fails_open_to_no_attribution(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import nudge_unrouted_sizing as sizing

    _sizing(root, OWN)
    _touch(root, OWN)
    monkeypatch.setattr(sizing, "_read_touch_record_as_legacy_lines", lambda sink: ([], True))
    assert hook.unfired_sizings(_payload(root), SID) == ([], [])


def test_the_deny_leads_with_the_repo_relative_judged_target(root: Path) -> None:
    text = _deny_text(root, "src/mod.py")
    assert text.count("Judged write: src/mod.py.") == 1
    assert "Judged write: src/mod.py." in text.split("Sized S")[0].split("No sizing")[0]


def test_an_absolute_target_outside_the_repo_is_named_as_given(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere" / "mod.py"
    assert hook._judged_target(str(root), str(outside)) == outside.as_posix()
    assert hook.hand_write_deny(_payload(root), SID, str(outside)) is None


def test_a_scratch_target_is_not_denied_and_so_names_nothing(root: Path) -> None:
    assert hook.hand_write_deny(_payload(root), SID, str(root / "scratch" / "x.py")) is None


def test_the_session_scratch_root_is_admitted_realpath_normalised(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import temp_layout

    real = tmp_path / "real-scratch"
    (real / "scratchpad").mkdir(parents=True)
    link = tmp_path / "link-scratch"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink unavailable")
    monkeypatch.setattr(temp_layout, "scratch_root", lambda repo_root=None: link)
    assert hook.is_coordination_artifact(str(real / "scratchpad" / "x.py"))
    assert hook.is_coordination_artifact(str(link / "scratchpad" / "x.py"))
    assert hook.hand_write_deny(_payload(root), SID, str(real / "scratchpad" / "x.py")) is None
    assert not hook.is_coordination_artifact(str(tmp_path / "real-scratch-sibling" / "x.py"))
    assert hook.hand_write_deny(_payload(root), SID, str(root / "src" / "x.py")) is not None


def test_a_scratch_root_resolver_error_exempts_nothing_beyond_the_temp_dir(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import temp_layout

    def boom(repo_root=None):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(temp_layout, "scratch_root", boom)
    temp_dir = tmp_path / "temp-dir"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_dir))
    assert not hook.is_coordination_artifact(str(root / "scratch-root" / "scratchpad" / "x.py"))
    assert hook.is_coordination_artifact(str(Path(tempfile.gettempdir()) / "x.py"))


@pytest.mark.parametrize("ancestor", [lambda root, tmp: root, lambda root, tmp: root.parent, lambda root, tmp: Path(root.anchor)])
def test_a_registry_scratch_root_containing_the_repo_exempts_nothing(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ancestor) -> None:
    from coordinator_core import temp_layout

    monkeypatch.setattr(temp_layout, "scratch_root", lambda repo_root=None: ancestor(root, tmp_path))
    assert not hook.is_coordination_artifact(str(root / "src" / "x.py"))
    assert hook.hand_write_deny(_payload(root), SID, str(root / "src" / "x.py")) is not None


def test_a_same_day_non_terminal_sizing_only_read_is_attributed(root: Path) -> None:
    _sizing(root, OWN, "routed")
    _touch(root, OWN)
    assert hook.unfired_sizings(_payload(root), SID) == ([OWN], [OWN])
