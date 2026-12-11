"""A from= address folds to the live mirror route: `-lan` label dropped, case-insensitive, ambiguity stays a miss."""
import importlib.util
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("send_from_address_t", BIN / "unimatrix-send.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


send = _load()


def _row(name):
    return {"name": name, "unimatrixRemote": "kim@Mac-mini", "pid": 1}


def test_from_address_folds_to_lan_mirror():
    entries = [_row("example-retrieval-repo-b4.mac-mini-lan")]
    assert send._mirror_name("example-retrieval-repo-b4.Mac-mini", entries) == "example-retrieval-repo-b4.mac-mini-lan"


def test_exact_name_still_returns_own_name():
    entries = [_row("example-retrieval-repo-b4.mac-mini-lan")]
    assert send._mirror_name("example-retrieval-repo-b4.mac-mini-lan", entries) == "example-retrieval-repo-b4.mac-mini-lan"


def test_two_distinct_mirrors_matching_the_fold_stay_a_miss():
    entries = [_row("example-retrieval-repo-b4.mac-mini-lan"), _row("example-retrieval-repo-b4.MAC-MINI-lan")]
    assert send._mirror_name("example-retrieval-repo-b4.Mac-mini", entries) == ""


def test_an_exact_local_session_name_is_never_folded_onto_a_mirror():
    entries = [_row("example-retrieval-repo-b4.mac-mini-lan"), {"name": "example-retrieval-repo-b4.Mac-mini", "pid": 2}]
    assert send._mirror_name("example-retrieval-repo-b4.Mac-mini", entries) == ""


def test_unrelated_name_is_a_miss():
    assert send._mirror_name("other.Mac-mini", [_row("example-retrieval-repo-b4.mac-mini-lan")]) == ""
