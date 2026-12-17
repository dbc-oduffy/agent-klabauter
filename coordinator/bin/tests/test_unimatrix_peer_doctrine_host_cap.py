"""Per-host combined seed cap: a host's peer block plus the coordinator-doctrine block fit the 4,500-byte seed cap."""
import pytest

from test_unimatrix_install import ui

pytestmark = [
    pytest.mark.complete,
    pytest.mark.designed_red(
        reason="red until DoE shrinks its 5,175 B coordinator-doctrine block (memo peer-doctrine-launch-reference-to-live-peers)"
    ),
]

HOST_SEED_CAP_BYTES = 4500
_registry = ui._load_host_registry()
FOREIGN_HOSTS = [h for h in _registry.ids() if _registry.spec(h).foreign]


@pytest.mark.parametrize("host", FOREIGN_HOSTS)
def test_peer_block_plus_coordinator_doctrine_fit_the_host_seed_cap(tmp_path, host):
    root, _rung, detail = ui.resolve_doctrine()
    if root is None:
        pytest.skip(f"no coordinator doctrine source on this box: {detail}")
    peer = ui.render_peer_doctrine(tmp_path, host=host)
    assert peer.startswith(ui.DOCTRINE_BEGIN)
    # The seeder's own accounting (it adds the existing-file note to the block size), not a raw len() sum.
    doctrine = ui._seed().render_coordinator_doctrine(root, cap_bytes=HOST_SEED_CAP_BYTES - len(peer.encode("utf-8")))
    assert doctrine.startswith(ui._seed().DOCTRINE_BEGIN)
