"""Admin inventory is separate from network authorization and purchased contracts."""
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from api.admin.inventory import Node, Plan, probe
from panel.imperia_local import LocalNodes
from panel.subscription_json import Source


@pytest.mark.parametrize("origin", [
    "http://example.invalid", "https://127.0.0.1", "https://10.0.0.1", "https://[::1]",
    "https://localhost", "https://example.local", "https://127.1", "https://user@example.invalid",
    "https://example.invalid:99999", "https://example.invalid/json/test", "https://example.invalid?data",
    "https://example.invalid#secret", "https://example.invalid\\path", "https://host.invalid:0",
])
def test_invalid_node(origin):
    with pytest.raises(ValidationError):
        Node(label="Demo", origin=origin, enabled=True)


def test_node_contract():
    node = dict(label="Demo", origin="https://EXAMPLE.INVALID:443/", enabled=False)
    assert Node(**node).origin == "https://example.invalid"
    for extra in ({"id": 2}, {"revision": 1}, {"token": "private"}, {"status": "ready"}, {"enabled": 1}):
        with pytest.raises(ValidationError):
            Node(**(node | extra))


@pytest.mark.asyncio
async def test_node_status_requires_exact_trusted_source_and_real_json():
    origin = "https://test.invalid:8443"
    source = Source("demo", "Demo", origin, "fixture", uuid4())
    node = {"enabled": True, "origin": origin}
    trusted = {origin: (source, lambda: LocalNodes().transport([source]))}
    assert await probe(node, trusted) == "ready"
    assert await probe(dict(node, enabled=False), trusted) == "disabled"
    assert await probe(dict(node, origin="https://test.invalid"), trusted) == "isolated"
    assert await probe(node, {}) == "isolated"
    assert await probe(dict(node, origin="https://demo.invalid"), {}) == "simulated"
    assert await probe(node, {origin: (source, lambda: httpx.MockTransport(
        lambda _: httpx.Response(200, json=[{"outbounds": []}]),
    ))}) == "failed"


@pytest.mark.parametrize("tiers", [[], [(0, 100)], [(1, 0)], [(1, 100), (1, 200)], [(1, 100), (3, 100)],
                                   [(1, 101), (3, 100)], [(True, 1)], [(1, 2**53)]])
def test_bad_admin_tier(tiers):
    with pytest.raises(ValueError):
        Plan(name="Demo", duration_days=90, base_tickets=1, is_active=True,
             tiers=[dict(device_limit=d, total_kopecks=p) for d, p in tiers]).tariff()
