"""Full JSON in, new client profiles out. No sockets or real client credentials."""
import asyncio
from dataclasses import replace
import json
from uuid import uuid4

import httpx
import pytest

from panel import subscription_json as sub
from tests.check_node_deploy import SETTINGS

A = sub.Source("a", "Финляндия", "https://a.invalid:2096", "device_A", uuid4())
B = sub.Source("b", "Германия", "https://b.invalid", "device_B", uuid4())


def proxy(source=A, tag="proxy", port=443):
    return {"protocol": "vless", "tag": tag, "settings": {
        "address": source.node + ".invalid", "port": port, "id": str(source.client_uuid),
        "flow": "xtls-rprx-vision", "encryption": "none",
    }, "streamSettings": {"network": "tcp", "security": "reality",
                          "realitySettings": {"serverName": "sni.invalid"}}}


def config(*outbounds):
    return {"remarks": "panel only", "inbounds": [{"listen": "0.0.0.0"}],
            "dns": {"servers": ["panel.invalid"]}, "routing": {"rules": ["ignore"]},
            "outbounds": [{"protocol": "freedom", "tag": "direct"}, *outbounds,
                          {"protocol": "blackhole", "tag": "block"},
                          {"protocol": "dns", "tag": "proxy"}]}


def extract(payload, source=A):
    return sub.extract_proxies(json.dumps(payload).encode(), source)


def test_installer_and_backend_agree():
    assert SETTINGS["subJsonPath"] == sub.JSON_PATH == "/json/"
    assert A.url == "https://a.invalid:2096/json/device_A"
    assert A.sub_id not in repr(A) and str(A.client_uuid) not in repr(A)


@pytest.mark.parametrize("changes", [
    {"origin": "http://a.invalid"}, {"origin": "https://a.invalid/sub/"},
    {"origin": "https://user@a.invalid"}, {"origin": "https://a.invalid?a=b"},
    {"sub_id": "../sub"}, {"sub_id": "id?format=plain"}, {"sub_id": ""},
    {"node": "bad tag"}, {"label": " "},
])
def test_configured_source_is_a_single_origin(changes):
    with pytest.raises(ValueError):
        replace(A, **changes)


def test_extract_only_proxy_and_deduplicate():
    original = proxy()
    out, = extract([config(original, proxy(tag="proxy-2"), proxy(tag="other")),
                    config(proxy()), None, "vless://invalid"])
    assert out == dict(original, tag="proxy-a-1")
    assert original["tag"] == "proxy"
    assert out["streamSettings"] == original["streamSettings"]
    assert not extract(config(proxy(B)))


def test_nested_vnext_and_only_the_current_client():
    nested = proxy()
    target = {"address": "one.invalid", "port": 8443, "users": [{"id": str(A.client_uuid)}]}
    nested["settings"] = {"vnext": [target]}
    assert extract(config(nested))[0]["settings"] == nested["settings"]
    target["users"].append({"id": str(B.client_uuid)})
    assert extract(config(nested)) == []


def test_password_proxy_requires_provisioned_secret():
    outbound = {"tag": "proxy", "protocol": "trojan", "settings": {"servers": [
        {"address": "server.invalid", "port": 443, "password": "test-secret"}]}}
    assert not extract(config(outbound))
    assert extract(config(outbound), replace(A, password="test-secret"))
    assert not extract(config(outbound), replace(A, password="other"))


@pytest.mark.parametrize("bad", [
    {}, [], "vless://bad", None, {"outbounds": "bad"}, config(proxy(port=0)),
    config(proxy(port=True)), config(dict(proxy(), settings={"id": str(A.client_uuid)})),
    config(dict(proxy(), proxySettings={"tag": "direct"})),
    config(dict(proxy(), streamSettings={"sockopt": {"dialerProxy": "x"}})),
    config(dict(proxy(), streamSettings="bad")), config(dict(proxy(), mux=5)),
])
def test_reject_invalid_or_incomplete_outbounds(bad):
    assert extract(bad) == []


@pytest.mark.asyncio
async def test_auto_then_manual_with_multiple_transports_and_overlapping_tags():
    seen = []
    both = asyncio.Event()

    async def handler(request):
        assert request.method == "GET" and request.headers["accept"] == "application/json"
        assert not any(h in request.headers for h in ("cookie", "authorization", "x-hwid"))
        seen.append(str(request.url))
        if len(seen) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        if str(request.url) == A.url:
            return httpx.Response(200, json=[config(proxy()), config(proxy(port=8443))])
        return httpx.Response(200, json=config(proxy(B)))

    profiles = await sub.aggregate([A, B], transport=httpx.MockTransport(handler))
    assert sorted(seen) == [A.url, B.url]
    assert [p["remarks"] for p in profiles] == ["Автовыбор", "Финляндия", "Германия"]
    auto, one, two = profiles
    assert auto["outbounds"] == one["outbounds"] + two["outbounds"]
    assert [o["tag"] for o in auto["outbounds"]] == ["proxy-a-1", "proxy-a-2", "proxy-b-1"]
    for p in (auto, one):
        balancer, = p["routing"]["balancers"]
        assert balancer["strategy"] == {"type": "leastPing"}
        assert p["routing"]["rules"][0]["balancerTag"] == balancer["tag"]
        assert balancer["selector"] == p["observatory"]["subjectSelector"] == ["proxy-"]
        assert p["observatory"]["probeUrl"].startswith("https://test.klac.website/")
    assert "observatory" not in two and "routing" not in two
    assert str(A.client_uuid) not in json.dumps(two)
    assert str(B.client_uuid) not in json.dumps(one)
    encoded = json.dumps(profiles)
    for forbidden in ("panel only", "panel.invalid", "0.0.0.0", "freedom", "blackhole", "vless://"):
        assert forbidden not in encoded


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "network", "timeout", "redirect", "error", "bad-json", "plain", "base64", "stale",
    "oversized", "invalid-bytes", "nonfinite", "empty",
])
async def test_partial_failure_is_retried_on_the_next_request(failure, monkeypatch):
    attempted = []
    monkeypatch.setattr(sub, "REQUEST_SECONDS", 0.1)

    async def handler(request):
        attempted.append(str(request.url))
        if str(request.url) == B.url:
            return httpx.Response(200, json=[config(proxy(B))])
        if attempted.count(A.url) > 1:
            return httpx.Response(200, json=[config(proxy())])
        if failure == "network":
            raise httpx.ConnectError("unreachable")
        if failure == "timeout":
            await asyncio.sleep(2)
        if failure == "redirect":
            return httpx.Response(302, headers={"location": "https://a.invalid/sub/other"})
        if failure == "error":
            return httpx.Response(500, json=config(proxy()))
        if failure == "stale":
            return httpx.Response(200, json=config(proxy(B)))
        content = {"bad-json": b"{", "plain": b"vless://no", "base64": b"dmxlc3M6Ly8=",
                   "oversized": b" " * sub.MAX_BYTES + b"[]", "empty": b"[]",
                   "invalid-bytes": b"\xff", "nonfinite": b"[NaN]"}[failure]
        return httpx.Response(200, content=content)

    first = await sub.aggregate([A, B], transport=httpx.MockTransport(handler))
    assert [p["remarks"] for p in first] == ["Автовыбор", B.label]
    assert first[0]["outbounds"] == first[1]["outbounds"]
    assert str(A.client_uuid) not in json.dumps(first)
    second = await sub.aggregate([A, B], transport=httpx.MockTransport(handler))
    assert [p["remarks"] for p in second] == ["Автовыбор", A.label, B.label]
    assert sorted(attempted) == [A.url, A.url, B.url, B.url]


@pytest.mark.asyncio
async def test_no_nodes_no_profiles():
    assert await sub.aggregate([]) == []
    result = await sub.aggregate([A, B], transport=httpx.MockTransport(
        lambda request: httpx.Response(200, text="vless://invalid")))
    assert result == []
