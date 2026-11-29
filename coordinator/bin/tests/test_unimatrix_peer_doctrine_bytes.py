"""The installed rules document belongs to its operator outside the managed blocks."""
import pytest

from test_unimatrix_install import ui

pytestmark = pytest.mark.complete


@pytest.mark.parametrize("original", [
    pytest.param(b"first rule\r\nsecond rule\r\n", id="crlf"),
    pytest.param(b"no final newline", id="unterminated"),
    pytest.param(b"keep blank lines\n\n\n", id="trailing-blank-lines"),
    pytest.param(b" \t\r\n\t ", id="whitespace-only"),
])
def test_peer_doctrine_roundtrip_keeps_operator_bytes(tmp_path, original):
    path = tmp_path / "AGENTS.md"
    path.write_bytes(original)
    block = ui.render_peer_doctrine(tmp_path)
    assert ui.seed_peer_doctrine(path, block) == "added"
    enrolled = path.read_bytes()
    assert enrolled.startswith(original)
    assert ui.seed_peer_doctrine(path, block) == "present"
    assert path.read_bytes() == enrolled
    assert ui.unseed_peer_doctrine(path) == "removed"
    assert path.read_bytes() == original


def test_peer_doctrine_update_keeps_operator_edits_on_both_sides(tmp_path):
    path = tmp_path / "AGENTS.md"
    path.write_bytes(b"operator rule")
    block = ui.render_peer_doctrine(tmp_path)
    ui.seed_peer_doctrine(path, block)
    prefix = b"edited operator rule  \t"
    suffix = b"\r\nnew operator section\r\n\r\n"
    path.write_bytes(path.read_bytes().replace(b"operator rule", prefix, 1) + suffix)
    assert ui.seed_peer_doctrine(path, block.replace("colleague", "peer")) == "updated"
    assert ui.unseed_peer_doctrine(path) == "removed"
    assert path.read_bytes() == prefix + suffix


@pytest.mark.parametrize("preexisting", [False, True], ids=["missing", "empty"])
@pytest.mark.parametrize("peer_first", [False, True], ids=["coordinator-first", "peer-first"])
def test_both_doctrine_blocks_restore_original_file_existence(tmp_path, preexisting, peer_first):
    path = tmp_path / "AGENTS.md"
    if preexisting:
        path.write_bytes(b"")
    assert ui.seed_peer_doctrine(path, ui.render_peer_doctrine(tmp_path)) == (
        "added" if preexisting else "created")
    seed = ui._seed()
    begin, end = seed.DOCTRINE_BEGIN, seed.DOCTRINE_END
    assert seed.seed_block(path, f"{begin}\ncoordinator rule\n{end}\n", begin, end) == "added"
    if peer_first:
        assert ui.unseed_peer_doctrine(path) == "removed"
        assert seed.unseed_block(path, begin, end) == "removed"
    else:
        assert seed.unseed_block(path, begin, end) == "removed"
        assert ui.unseed_peer_doctrine(path) == "removed"
    assert path.exists() == preexisting
    if preexisting:
        assert path.read_bytes() == b""


@pytest.mark.parametrize("update", [False, True], ids=["uninstall", "upgrade-then-uninstall"])
def test_legacy_peer_doctrine_crlf_keeps_ambiguous_separator(tmp_path, update):
    path = tmp_path / "AGENTS.md"
    block = ui.render_peer_doctrine(tmp_path)
    original = b"operator rule\r\n\r\n"
    path.write_bytes(original + block.encode("utf-8").replace(b"\n", b"\r\n"))
    if update:
        assert ui.seed_peer_doctrine(path, block.replace("colleague", "peer")) == "updated"
    assert ui.unseed_peer_doctrine(path) == "removed"
    assert path.read_bytes() == original


