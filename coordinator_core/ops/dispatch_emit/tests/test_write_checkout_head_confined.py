"""`write_checkout_head` writes `.git/HEAD` only under the pytest temp tree."""

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head


def test_a_root_under_tmp_path_gets_a_head(tmp_path):
    write_checkout_head(tmp_path / "repo")
    assert (tmp_path / "repo" / ".git" / "HEAD").read_text(encoding="ascii").startswith("ref: ")


@pytest.mark.parametrize("bad", ["", "relative/root"])
def test_an_empty_or_relative_root_is_refused(bad):
    with pytest.raises(AssertionError):
        write_checkout_head(Path(bad))


def test_an_absolute_root_outside_the_temp_tree_is_refused():
    outside = Path(__file__).resolve().parents[4] / "scratch-not-a-fixture"
    with pytest.raises(AssertionError):
        write_checkout_head(outside)
    assert not outside.exists()
